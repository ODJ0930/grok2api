"""Local CloakBrowser bridge for protected Grok Imagine image/video generation.

The API container calls this small host service.  The service uses Grok's own
Imagine controls inside CloakBrowser, allowing the website JavaScript to add
the request metadata that Cloudflare expects.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import re
import signal
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
from cloakbrowser import launch


def _toml_string(path: Path, key: str) -> str:
    raw = path.read_text(encoding="utf-8")
    match = re.search(rf'(?m)^{re.escape(key)}\s*=\s*"([^"]*)"\s*$', raw)
    return match.group(1).strip() if match else ""


def _click_if_visible(page: Any, *, text: str | None = None, aria: str | None = None) -> bool:
    locator = page.get_by_text(text, exact=True) if text else page.get_by_role("button", name=aria)
    for index in range(locator.count() - 1, -1, -1):
        candidate = locator.nth(index)
        try:
            if candidate.is_visible():
                candidate.click(timeout=5_000)
                page.wait_for_timeout(700)
                return True
        except Exception:
            continue
    return False


class CloakVideoGenerator:
    def __init__(self, *, proxy: str | None, headed: bool, project_root: Path) -> None:
        self.proxy = proxy
        self.project_root = project_root
        self.browser = launch(
            headless=not headed,
            proxy=proxy,
            humanize=True,
            locale="en-US",
            timezone="America/New_York",
        )

    def close(self) -> None:
        self.browser.close()

    def _open_page(self, token: str) -> tuple[Any, Any]:
        clean_token = token[4:] if token.startswith("sso=") else token
        context = self.browser.new_context(locale="en-US", timezone_id="America/New_York")
        context.add_cookies(
            [
                {"name": name, "value": clean_token, "domain": ".grok.com", "path": "/", "secure": True, "httpOnly": True}
                for name in ("sso", "sso-rw")
            ]
        )
        page = context.new_page()
        navigation = page.goto(
            "https://grok.com/imagine",
            wait_until="domcontentloaded",
            timeout=120_000,
        )
        if navigation is not None and navigation.status >= 400:
            context.close()
            raise RuntimeError(f"Imagine navigation returned {navigation.status}")
        page.wait_for_timeout(5_000)
        _click_if_visible(page, text="Get Started")
        _click_if_visible(page, aria="Skip tour")
        _click_if_visible(page, text="Allow All")
        _click_if_visible(page, aria="Close preference center")
        return context, page

    def _materialize_references(
        self,
        references: list[dict[str, str]],
        directory: Path,
    ) -> list[str]:
        paths: list[str] = []
        client: httpx.Client | None = None
        try:
            for index, item in enumerate(references):
                mime = str(item.get("mime") or "").split(";", 1)[0].lower()
                if item.get("data"):
                    raw = base64.b64decode(str(item["data"]), validate=True)
                elif item.get("url"):
                    if client is None:
                        client = httpx.Client(proxy=self.proxy, timeout=60, follow_redirects=True)
                    response = client.get(str(item["url"]))
                    response.raise_for_status()
                    raw = response.content
                    mime = mime or response.headers.get("content-type", "").split(";", 1)[0].lower()
                else:
                    raise ValueError(f"reference image {index} has no data or url")
                if not raw or len(raw) > 20 * 1024 * 1024:
                    raise ValueError(f"reference image {index} must be between 1 byte and 20 MB")
                if mime not in {"image/jpeg", "image/jpg", "image/png", "image/webp"}:
                    raise ValueError(f"unsupported reference image type: {mime or 'unknown'}")
                supplied_name = Path(str(item.get("filename") or "")).name
                suffix = Path(supplied_name).suffix.lower()
                if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                    suffix = mimetypes.guess_extension(mime) or ".jpg"
                path = directory / f"reference-{index + 1:02d}{suffix}"
                path.write_bytes(raw)
                paths.append(str(path))
            return paths
        finally:
            if client is not None:
                client.close()

    def _attach_references(self, page: Any, paths: list[str]) -> None:
        if not paths:
            return
        page.get_by_role("button", name="Upload").last.click(timeout=10_000)
        page.wait_for_timeout(500)
        upload_media = page.get_by_role("button", name="Upload media", exact=True)
        with page.expect_file_chooser(timeout=10_000) as chooser_info:
            upload_media.last.click(timeout=10_000)
        chooser_info.value.set_files(paths)
        page.wait_for_function(
            """expected => document.querySelectorAll('img[src^="blob:"]').length >= expected""",
            arg=len(paths),
            timeout=60_000,
        )

    @staticmethod
    def _set_aspect_ratio(page: Any, aspect_ratio: str) -> None:
        page.get_by_role("button", name="Aspect Ratio").last.click(timeout=10_000)
        page.wait_for_timeout(400)
        page.get_by_text(aspect_ratio, exact=True).last.click(timeout=10_000)

    def generate(
        self,
        *,
        token: str,
        prompt: str,
        seconds: int,
        aspect_ratio: str,
        resolution: str,
        timeout_s: int,
        reference_images: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        context, page = self._open_page(token)
        try:
            page.get_by_text("Video", exact=True).last.click(timeout=10_000)
            page.wait_for_timeout(700)
            page.get_by_text(resolution, exact=True).last.click(timeout=10_000)
            page.get_by_text(f"{seconds}s", exact=True).last.click(timeout=10_000)
            self._set_aspect_ratio(page, aspect_ratio)

            with tempfile.TemporaryDirectory(prefix="cloakrefs-") as tmp:
                paths = self._materialize_references(
                    list(reference_images or []), Path(tmp)
                )
                self._attach_references(page, paths)

                editor = page.locator('[contenteditable="true"][aria-label="Ask Grok anything"]')
                editor.last.fill(prompt)
                page.wait_for_timeout(500)
                with page.expect_response(
                    lambda response: "/rest/app-chat/conversations/new" in response.url,
                    timeout=120_000,
                ) as response_info:
                    page.get_by_role("button", name="Submit").last.click(timeout=10_000)
                response = response_info.value
                if response.status != 200:
                    raw = response.text()
                    raise RuntimeError(f"Imagine generation returned {response.status}: {raw[:500]}")

            page.wait_for_url("**/imagine/post/*", timeout=timeout_s * 1_000)
            post_id = page.url.rstrip("/").rsplit("/", 1)[-1]
            page.wait_for_function(
                """postId => Array.from(document.querySelectorAll('video'))
                     .some(video => (video.currentSrc || video.src || '').includes(postId))""",
                arg=post_id,
                timeout=timeout_s * 1_000,
            )
            media = page.locator("video").evaluate_all(
                """(videos, postId) => videos.map(video => ({
                  src: video.currentSrc || video.src || '',
                  poster: video.poster || '',
                  duration: Number.isFinite(video.duration) ? video.duration : 0
                })).find(item => item.src.includes(postId)) || null""",
                post_id,
            )
            if not isinstance(media, dict) or not media.get("src"):
                raise RuntimeError("Imagine completed without a retrievable video URL")
            return {
                "video_url": str(media["src"]),
                "thumbnail_url": str(media.get("poster") or ""),
                "post_id": post_id,
                "duration": media.get("duration") or seconds,
            }
        finally:
            context.close()

    def generate_image(
        self,
        *,
        token: str,
        prompt: str,
        aspect_ratio: str,
        quality: str,
        n: int,
        timeout_s: int,
        reference_images: list[dict[str, str]],
    ) -> dict[str, Any]:
        context, page = self._open_page(token)
        try:
            page.get_by_text("Image", exact=True).last.click(timeout=10_000)
            page.wait_for_timeout(500)
            page.get_by_text(quality.title(), exact=True).last.click(timeout=10_000)
            self._set_aspect_ratio(page, aspect_ratio)

            def patch_request(route: Any, request: Any) -> None:
                try:
                    payload = json.loads(request.post_data or "{}")
                    payload["imageGenerationCount"] = n
                    route.continue_(post_data=json.dumps(payload, ensure_ascii=False))
                except Exception:
                    route.continue_()

            page.route("**/rest/app-chat/conversations/new", patch_request)
            with tempfile.TemporaryDirectory(prefix="cloakrefs-") as tmp:
                paths = self._materialize_references(reference_images, Path(tmp))
                self._attach_references(page, paths)
                editor = page.locator('[contenteditable="true"][aria-label="Ask Grok anything"]')
                editor.last.fill(prompt)
                page.wait_for_timeout(500)
                with page.expect_response(
                    lambda response: "/rest/app-chat/conversations/new" in response.url,
                    timeout=120_000,
                ) as response_info:
                    page.get_by_role("button", name="Submit").last.click(timeout=10_000)
                response = response_info.value
                if response.status != 200:
                    raw = response.text()
                    raise RuntimeError(f"Imagine image generation returned {response.status}: {raw[:500]}")

            page.wait_for_url("**/imagine/post/*", timeout=timeout_s * 1_000)
            post_id = page.url.rstrip("/").rsplit("/", 1)[-1]
            page.wait_for_function(
                """postId => Array.from(document.querySelectorAll('img'))
                     .some(image => (image.src || '').includes('/generated/' + postId + '/'))""",
                arg=post_id,
                timeout=timeout_s * 1_000,
            )
            urls = page.locator("img").evaluate_all(
                """(images, postId) => Array.from(new Set(images.map(image => image.src || '')
                     .filter(src => src.includes('/generated/' + postId + '/'))))""",
                post_id,
            )
            if not urls:
                raise RuntimeError("Imagine completed without a retrievable image URL")
            return {
                "post_id": post_id,
                "images": [
                    {"id": post_id if index == 0 else f"{post_id}-{index + 1}", "url": url}
                    for index, url in enumerate(urls[:n])
                ],
            }
        finally:
            context.close()


class BridgeServer(HTTPServer):
    generator: CloakVideoGenerator
    bridge_key: str
    timeout_s: int


class Handler(BaseHTTPRequestHandler):
    server: BridgeServer

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"cloakbridge: {self.address_string()} {fmt % args}", flush=True)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        supplied = self.headers.get("X-Bridge-Key", "")
        return bool(supplied) and hmac.compare_digest(supplied, self.server.bridge_key)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(200, {"status": "ok", "browser": "cloakbrowser"})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in {"/v1/video", "/v1/image"}:
            self._json(404, {"error": "not_found"})
            return
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 160 * 1024 * 1024:
                raise ValueError("invalid request size")
            body = json.loads(self.rfile.read(length))
            token = str(body.get("token") or "")
            prompt = str(body.get("prompt") or "").strip()
            seconds = int(body.get("seconds") or 6)
            aspect_ratio = str(body.get("aspect_ratio") or "9:16")
            resolution = str(body.get("resolution") or "480p")
            references = body.get("reference_images") or []
            if not isinstance(references, list):
                raise ValueError("reference_images must be a list")
            if not token or not prompt:
                raise ValueError("token and prompt are required")
            if self.path == "/v1/image":
                if len(references) > 5:
                    raise ValueError("image generation supports at most 5 reference images")
                quality = str(body.get("quality") or "speed").lower()
                n = int(body.get("n") or 1)
                if quality not in {"speed", "quality"}:
                    raise ValueError("quality must be speed or quality")
                if not 1 <= n <= 12:
                    raise ValueError("n must be between 1 and 12")
                if aspect_ratio not in ("2:3", "3:2", "1:1", "9:16", "16:9"):
                    raise ValueError("unsupported aspect ratio")
                result = self.server.generator.generate_image(
                    token=token,
                    prompt=prompt,
                    aspect_ratio=aspect_ratio,
                    quality=quality,
                    n=n,
                    timeout_s=self.server.timeout_s,
                    reference_images=references,
                )
                self._json(200, result)
                return
            if len(references) > 7:
                raise ValueError("video generation supports at most 7 reference images")
            if seconds not in (6, 10):
                raise ValueError("seconds must be 6 or 10")
            if aspect_ratio not in ("2:3", "3:2", "1:1", "9:16", "16:9"):
                raise ValueError("unsupported aspect ratio")
            if resolution not in ("480p", "720p"):
                raise ValueError("unsupported resolution")
            result = self.server.generator.generate(
                token=token,
                prompt=prompt,
                seconds=seconds,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                timeout_s=self.server.timeout_s,
                reference_images=references,
            )
            self._json(200, result)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            self._json(502, {"error": str(exc)})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=int, default=420)
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    config_path = args.project_root.resolve() / "data" / "config.toml"
    proxy = _toml_string(config_path, "proxy_url") or None
    bridge_key = _toml_string(config_path, "api_key")
    if not bridge_key:
        raise RuntimeError("app.api_key is required for the browser bridge")

    generator = CloakVideoGenerator(
        proxy=proxy,
        headed=args.headed,
        project_root=args.project_root.resolve(),
    )
    server = BridgeServer((args.host, args.port), Handler)
    server.generator = generator
    server.bridge_key = bridge_key
    server.timeout_s = args.timeout

    def stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"cloakbridge: listening on {args.host}:{args.port} headless={not args.headed}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        generator.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
