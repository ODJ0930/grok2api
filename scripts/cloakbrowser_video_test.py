"""Run a Grok Imagine video request inside the local CloakBrowser process.

This is a host-side diagnostic.  It reads the existing grok2api account and
proxy configuration, injects the SSO cookies into a real browser context, and
performs the protected app-chat request through ``window.fetch``.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from cloakbrowser import launch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
RESULTS_DIR = DATA_DIR / "test-results"


def _read_setting(name: str) -> str:
    raw = (DATA_DIR / "config.toml").read_text(encoding="utf-8")
    match = re.search(rf'(?m)^{re.escape(name)}\s*=\s*"([^"]*)"\s*$', raw)
    return match.group(1).strip() if match else ""


def _active_token() -> str:
    with sqlite3.connect(DATA_DIR / "accounts.db") as conn:
        row = conn.execute(
            """
            SELECT token
            FROM accounts
            WHERE status = 'active' AND deleted_at IS NULL
            ORDER BY CASE pool WHEN 'super' THEN 0 WHEN 'heavy' THEN 1 ELSE 2 END,
                     updated_at DESC
            LIMIT 1
            """
        ).fetchone()
    if not row or not row[0]:
        raise RuntimeError("no active Grok account found")
    token = str(row[0])
    return token[4:] if token.startswith("sso=") else token


def _payload(prompt: str, seconds: int, aspect_ratio: str, resolution: str) -> dict[str, Any]:
    return {
        "temporary": True,
        "modelName": "imagine-video-gen",
        "message": f"{prompt.strip()} --mode=custom",
        "fileAttachments": [],
        "enableSideBySide": False,
        "responseMetadata": {
            "experiments": [],
            "modelConfigOverride": {
                "modelMap": {
                    "videoGenModelConfig": {
                        "mode": "custom",
                        "aspectRatio": aspect_ratio,
                        "videoLength": seconds,
                        "resolutionName": resolution,
                    }
                }
            },
        },
    }


FETCH_SCRIPT = r"""
async ({payload, timeoutMs}) => {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch('/rest/app-chat/conversations/new', {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Accept': 'text/event-stream',
        'Content-Type': 'application/json'
      },
      body: JSON.stringify(payload),
      signal: controller.signal
    });
    const result = {
      status: response.status,
      contentType: response.headers.get('content-type') || '',
      chunks: [],
      video: null,
      errorText: ''
    };
    if (!response.ok || !response.body) {
      result.errorText = (await response.text()).slice(0, 2000);
      return result;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = '';
    const scan = (text) => {
      const lines = text.split(/\r?\n/);
      pending = lines.pop() || '';
      for (const line of lines) {
        if (!line.startsWith('data:')) continue;
        const data = line.slice(5).trim();
        if (!data || data === '[DONE]') continue;
        try {
          const parsed = JSON.parse(data);
          result.chunks.push(parsed);
          if (result.chunks.length > 30) result.chunks.shift();
          const stack = [parsed];
          while (stack.length) {
            const value = stack.pop();
            if (!value || typeof value !== 'object') continue;
            if (value.streamingVideoGenerationResponse) {
              result.video = value.streamingVideoGenerationResponse;
            }
            for (const child of Object.values(value)) {
              if (child && typeof child === 'object') stack.push(child);
            }
          }
        } catch (_) {}
      }
    };
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      scan(pending + decoder.decode(value, {stream: true}));
    }
    scan(pending + decoder.decode());
    return result;
  } catch (error) {
    return {
      status: 0,
      contentType: '',
      chunks: [],
      video: null,
      errorText: String(error && (error.stack || error.message) || error)
    };
  } finally {
    clearTimeout(timer);
  }
}
"""


def _find_streaming_video(value: Any) -> dict[str, Any] | None:
    stack = [value]
    while stack:
        current = stack.pop()
        if not isinstance(current, dict):
            continue
        video = current.get("streamingVideoGenerationResponse")
        if isinstance(video, dict):
            return video
        stack.extend(child for child in current.values() if isinstance(child, dict))
    return None


def _parse_sse(raw: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    chunks: list[dict[str, Any]] = []
    video: dict[str, Any] | None = None
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        chunks.append(parsed)
        found = _find_streaming_video(parsed)
        if found is not None:
            video = found
    return chunks[-30:], video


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


def _run_ui_generation(page: Any, args: argparse.Namespace) -> dict[str, Any]:
    """Use the website controls so its own JavaScript builds the request."""
    _click_if_visible(page, text="Get Started")
    _click_if_visible(page, aria="Skip tour")
    _click_if_visible(page, text="Allow All")
    _click_if_visible(page, aria="Close preference center")

    page.get_by_text("Video", exact=True).last.click(timeout=10_000)
    page.wait_for_timeout(700)
    page.get_by_text(args.resolution, exact=True).last.click(timeout=10_000)
    page.get_by_text(f"{args.seconds}s", exact=True).last.click(timeout=10_000)

    aspect_button = page.get_by_role("button", name="Aspect Ratio")
    aspect_button.last.click(timeout=10_000)
    page.wait_for_timeout(400)
    page.get_by_text(args.aspect_ratio, exact=True).last.click(timeout=10_000)

    editor = page.locator('[contenteditable="true"][aria-label="Ask Grok anything"]')
    editor.last.fill(args.prompt)
    page.wait_for_timeout(500)
    submit = page.get_by_role("button", name="Submit")
    with page.expect_response(
        lambda response: "/rest/app-chat/conversations/new" in response.url,
        timeout=120_000,
    ) as response_info:
        submit.last.click(timeout=10_000)
    response = response_info.value
    try:
        raw = response.text()
    except Exception as exc:
        raw = f"response-read-error: {exc}"
    chunks, video = _parse_sse(raw)
    return {
        "status": response.status,
        "contentType": response.headers.get("content-type", ""),
        "chunks": chunks,
        "video": video,
        "errorText": raw[:2_000] if response.status != 200 else "",
        "transport": "website-ui",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt", default="龙与地下城，史诗级电影画面")
    parser.add_argument("--seconds", type=int, choices=(6, 10), default=6)
    parser.add_argument("--aspect-ratio", choices=("2:3", "3:2", "1:1", "9:16", "16:9"), default="9:16")
    parser.add_argument("--resolution", choices=("480p", "720p"), default="480p")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument(
        "--ui",
        action="store_true",
        help="drive Grok Imagine controls instead of calling fetch directly",
    )
    parser.add_argument("--timeout", type=int, default=360)
    args = parser.parse_args()

    token = _active_token()
    proxy = _read_setting("proxy_url") or None
    payload = _payload(args.prompt, args.seconds, args.aspect_ratio, args.resolution)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    result_path = RESULTS_DIR / f"cloak-video-{stamp}.json"
    screenshot_path = RESULTS_DIR / f"cloak-video-{stamp}.png"

    browser = launch(
        headless=not args.headed,
        proxy=proxy,
        humanize=True,
        locale="en-US",
        timezone="America/New_York",
    )
    try:
        context = browser.new_context(locale="en-US", timezone_id="America/New_York")
        context.add_cookies(
            [
                {"name": "sso", "value": token, "domain": ".grok.com", "path": "/", "secure": True, "httpOnly": True},
                {"name": "sso-rw", "value": token, "domain": ".grok.com", "path": "/", "secure": True, "httpOnly": True},
            ]
        )
        page = context.new_page()
        response = page.goto(
            "https://grok.com/imagine",
            wait_until="domcontentloaded",
            timeout=120_000,
        )
        page.wait_for_timeout(5_000)
        nav_status = response.status if response else 0
        print(json.dumps({"stage": "navigate", "status": nav_status, "url": page.url, "title": page.title()}, ensure_ascii=False))

        modes = page.evaluate(
            """async () => {
              const r = await fetch('/rest/modes', {method: 'POST', credentials: 'include'});
              return {status: r.status, text: (await r.text()).slice(0, 1000)};
            }"""
        )
        print(json.dumps({"stage": "modes", "status": modes.get("status")}, ensure_ascii=False))

        if args.ui:
            result = _run_ui_generation(page, args)
        else:
            result = page.evaluate(
                FETCH_SCRIPT,
                {"payload": payload, "timeoutMs": args.timeout * 1000},
            )
        page.screenshot(path=str(screenshot_path), full_page=False)
        output = {
            "request": {
                "prompt": args.prompt,
                "seconds": args.seconds,
                "aspectRatio": args.aspect_ratio,
                "resolutionName": args.resolution,
            },
            "navigation": {"status": nav_status, "url": page.url, "title": page.title()},
            "modes": modes,
            "generation": result,
            "screenshot": str(screenshot_path),
        }
        result_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
        video = result.get("video") or {}
        print(
            json.dumps(
                {
                    "stage": "generation",
                    "status": result.get("status"),
                    "progress": video.get("progress"),
                    "videoUrl": bool(video.get("videoUrl") or video.get("mediaUrl")),
                    "error": result.get("errorText", "")[:500],
                    "resultFile": str(result_path),
                    "screenshot": str(screenshot_path),
                },
                ensure_ascii=False,
            )
        )
        return 0 if result.get("status") == 200 else 2
    finally:
        browser.close()


if __name__ == "__main__":
    sys.exit(main())
