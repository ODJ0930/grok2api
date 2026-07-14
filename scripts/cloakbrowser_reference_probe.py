"""Probe Grok Imagine reference-image limits with the local CloakBrowser."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from cloakbrowser import launch

from cloakbrowser_video_test import _active_token, _click_if_visible, _read_setting


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("image", "video"), required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--submit", action="store_true")
    parser.add_argument("--prompt", default="保持参考图主体特征，电影级画面")
    args = parser.parse_args()

    files = sorted(args.input_dir.glob("*.png"))[: args.count]
    if len(files) != args.count:
        raise RuntimeError(f"requested {args.count} files but found {len(files)}")

    result_dir = args.input_dir.parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    screenshot = result_dir / f"reference-{args.mode}-{args.count}-{stamp}.png"
    output_path = result_dir / f"reference-{args.mode}-{args.count}-{stamp}.json"
    uploads: list[dict[str, Any]] = []
    websocket_frames: list[str] = []
    network_requests: list[dict[str, Any]] = []

    browser = launch(
        headless=not args.headed,
        proxy=_read_setting("proxy_url") or None,
        humanize=True,
        locale="en-US",
        timezone="America/New_York",
    )
    try:
        context = browser.new_context(locale="en-US", timezone_id="America/New_York")
        token = _active_token()
        context.add_cookies(
            [
                {"name": name, "value": token, "domain": ".grok.com", "path": "/", "secure": True, "httpOnly": True}
                for name in ("sso", "sso-rw")
            ]
        )
        page = context.new_page()

        def on_response(response: Any) -> None:
            if "/rest/app-chat/upload-file" not in response.url:
                return
            item: dict[str, Any] = {"status": response.status, "url": response.url}
            try:
                body = response.json()
                item["fileMetadataId"] = body.get("fileMetadataId") or body.get("fileId")
                item["body"] = body
            except Exception:
                try:
                    item["text"] = response.text()[:500]
                except Exception:
                    pass
            uploads.append(item)

        def on_websocket(websocket: Any) -> None:
            if "/ws/imagine/listen" not in websocket.url:
                return
            websocket.on("framesent", lambda payload: websocket_frames.append(str(payload)))

        def on_request(request: Any) -> None:
            if "/rest/app-chat/" not in request.url and "upload" not in request.url.lower():
                return
            network_requests.append(
                {
                    "method": request.method,
                    "url": request.url,
                    "postData": (request.post_data or "")[:2_000_000],
                }
            )

        page.on("response", on_response)
        page.on("websocket", on_websocket)
        page.on("request", on_request)
        nav = page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=120_000)
        page.wait_for_timeout(5_000)
        _click_if_visible(page, text="Get Started")
        _click_if_visible(page, aria="Skip tour")
        _click_if_visible(page, text="Allow All")
        _click_if_visible(page, aria="Close preference center")

        page.get_by_text(args.mode.title(), exact=True).last.click(timeout=10_000)
        page.wait_for_timeout(800)
        upload = page.get_by_role("button", name="Upload")
        upload.last.click(timeout=10_000)
        page.wait_for_timeout(500)
        upload_media = page.get_by_role("button", name="Upload media", exact=True)
        with page.expect_file_chooser(timeout=10_000) as chooser_info:
            upload_media.last.click(timeout=10_000)
        chooser_info.value.set_files([str(path) for path in files])

        # Wait for every accepted file upload, or until the UI has been idle.
        last_count = -1
        stable_since = time.monotonic()
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            page.wait_for_timeout(500)
            if len(uploads) != last_count:
                last_count = len(uploads)
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= 4:
                break

        editor = page.locator('[contenteditable="true"][aria-label="Ask Grok anything"]')
        editor_text = editor.last.inner_text() if editor.count() else ""
        editor_html = editor.last.inner_html() if editor.count() else ""
        image_nodes = page.locator("img").evaluate_all(
            """images => images.map(image => ({
              src: image.src || '', alt: image.alt || '',
              width: image.width || 0, height: image.height || 0
            })).filter(item => item.src.startsWith('blob:') || item.src.startsWith('data:'))"""
        )
        submit = page.get_by_role("button", name="Submit")
        submit_disabled = submit.last.is_disabled() if submit.count() else None

        if args.submit:
            editor.last.fill(args.prompt)
            page.wait_for_timeout(500)
            submit.last.click(timeout=10_000)
            page.wait_for_timeout(8_000)

        page.screenshot(path=str(screenshot), full_page=False)
        output = {
            "mode": args.mode,
            "requested": args.count,
            "navigationStatus": nav.status if nav else 0,
            "uploads": uploads,
            "uploadCount": len(uploads),
            "uploadSuccessCount": sum(1 for item in uploads if item.get("status") == 200),
            "blobImageCount": len(image_nodes),
            "blobImages": image_nodes,
            "editorText": editor_text,
            "editorHtml": editor_html[:5_000],
            "submitDisabledBeforePrompt": submit_disabled,
            "websocketFrames": websocket_frames[-20:],
            "networkRequests": network_requests,
            "url": page.url,
            "screenshot": str(screenshot),
        }
        output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    "mode": args.mode,
                    "requested": args.count,
                    "uploadCount": len(uploads),
                    "uploadSuccessCount": output["uploadSuccessCount"],
                    "blobImageCount": len(image_nodes),
                    "submitDisabledBeforePrompt": submit_disabled,
                    "websocketFrameCount": len(websocket_frames),
                    "url": page.url,
                    "result": str(output_path),
                    "screenshot": str(screenshot),
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        browser.close()


if __name__ == "__main__":
    raise SystemExit(main())
