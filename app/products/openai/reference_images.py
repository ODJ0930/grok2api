"""Reference-image input parsing shared by Imagine image and video APIs."""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.platform.errors import ValidationError


MAX_IMAGE_REFERENCES = 5
MAX_VIDEO_REFERENCES = 7
MAX_REFERENCE_BYTES = 20 * 1024 * 1024
_DATA_URI = re.compile(r"^data:([^;,]+);base64,(.*)$", re.DOTALL | re.IGNORECASE)
_ALLOWED_MIME = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp"})


def _clean_name(value: str, index: int, mime: str) -> str:
    name = Path(value or "").name
    if name:
        return name
    ext = {"image/png": ".png", "image/webp": ".webp"}.get(mime, ".jpg")
    return f"reference-{index}{ext}"


def _from_data_uri(value: str, index: int) -> dict[str, str]:
    match = _DATA_URI.match(value.strip())
    if match is None:
        raise ValidationError(
            "reference image strings must be an http(s) URL or base64 data URI",
            param=f"reference_images.{index}",
        )
    mime = match.group(1).lower()
    if mime not in _ALLOWED_MIME:
        raise ValidationError(
            "reference image type must be JPEG, PNG, or WebP",
            param=f"reference_images.{index}",
        )
    encoded = re.sub(r"\s+", "", match.group(2))
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValidationError(
            "reference image contains invalid base64",
            param=f"reference_images.{index}",
        ) from exc
    if not raw or len(raw) > MAX_REFERENCE_BYTES:
        raise ValidationError(
            "each reference image must be between 1 byte and 20 MB",
            param=f"reference_images.{index}",
        )
    return {
        "filename": _clean_name("", index, mime),
        "mime": mime,
        "data": encoded,
    }


async def _from_upload(value: Any, index: int) -> dict[str, str]:
    raw = await value.read()
    if not raw or len(raw) > MAX_REFERENCE_BYTES:
        raise ValidationError(
            "each reference image must be between 1 byte and 20 MB",
            param=f"reference_images.{index}",
        )
    mime = str(getattr(value, "content_type", "") or "").lower()
    if mime not in _ALLOWED_MIME:
        raise ValidationError(
            "reference image type must be JPEG, PNG, or WebP",
            param=f"reference_images.{index}",
        )
    filename = _clean_name(str(getattr(value, "filename", "") or ""), index, mime)
    return {
        "filename": filename,
        "mime": mime,
        "data": base64.b64encode(raw).decode("ascii"),
    }


async def normalize_reference_images(
    values: Any,
    *,
    max_count: int,
) -> list[dict[str, str]]:
    """Normalize JSON URLs/data URIs or multipart files for the browser bridge."""
    if values is None or values == "":
        return []
    items = values if isinstance(values, list) else [values]
    if len(items) > max_count:
        raise ValidationError(
            f"reference_images supports at most {max_count} images",
            param="reference_images",
        )

    output: list[dict[str, str]] = []
    for index, item in enumerate(items):
        if hasattr(item, "read") and callable(item.read):
            output.append(await _from_upload(item, index))
            continue
        if isinstance(item, dict):
            if item.get("url"):
                item = str(item["url"])
            elif item.get("data"):
                mime = str(item.get("mime") or "image/png").lower()
                item = f"data:{mime};base64,{item['data']}"
            elif item.get("b64_json"):
                item = f"data:image/png;base64,{item['b64_json']}"
            else:
                raise ValidationError(
                    "reference image object requires url, data, or b64_json",
                    param=f"reference_images.{index}",
                )
        if not isinstance(item, str):
            raise ValidationError(
                "unsupported reference image input",
                param=f"reference_images.{index}",
            )
        parsed = urlparse(item)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            output.append({"url": item})
        else:
            output.append(_from_data_uri(item, index))
    return output


__all__ = [
    "MAX_IMAGE_REFERENCES",
    "MAX_VIDEO_REFERENCES",
    "MAX_REFERENCE_BYTES",
    "normalize_reference_images",
]
