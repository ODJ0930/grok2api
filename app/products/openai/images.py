"""OpenAI image generation backed by the current Grok ``/imagine`` surface.

Grok Imagine currently exposes two image controls: speed and quality.  Both
use the ``wss://grok.com/ws/imagine/listen`` protocol; quality is represented
by ``enable_pro=true``.  The obsolete chat-image, image-edit and video paths
are intentionally not part of this module.
"""

import asyncio
import base64
import binascii
import time
import uuid
from dataclasses import dataclass
from typing import AsyncGenerator

import orjson
import aiohttp

from app.control.account.enums import FeedbackKind
from app.control.model.registry import resolve as resolve_model
from app.dataplane.reverse.protocol.xai_assets import (
    infer_content_type,
    resolve_download_url,
)
from app.dataplane.reverse.transport.assets import download_asset
from app.dataplane.reverse.transport.imagine_ws import stream_images
from app.platform.config.snapshot import get_config
from app.platform.errors import RateLimitError, UpstreamError, ValidationError
from app.platform.logging.logger import logger
from app.platform.media_urls import local_image_url
from app.platform.storage import save_local_image

from ._format import make_chat_response, make_response_id, make_stream_chunk
from .chat import _feedback_kind


_RATIO_MAP: dict[str, str] = {
    "1280x720": "16:9",
    "16:9": "16:9",
    "720x1280": "9:16",
    "9:16": "9:16",
    "1792x1024": "3:2",
    "3:2": "3:2",
    "1024x1792": "2:3",
    "2:3": "2:3",
    "1024x1024": "1:1",
    "1:1": "1:1",
}

_SPEED_MODEL = "grok-imagine-speed"
_QUALITY_MODEL = "grok-imagine-quality"


@dataclass(slots=True)
class _ImageOutput:
    api_value: str
    markdown_value: str


def resolve_aspect_ratio(size: str) -> str:
    """Translate OpenAI image sizes to the aspect ratios used by Imagine."""
    return _RATIO_MAP.get((size or "").strip().lower(), "1:1")


def is_quality_model(model: str) -> bool:
    return model == _QUALITY_MODEL


def max_images_for(model: str) -> int:
    """The current Imagine UI allows up to twelve images per request."""
    return 12


def _validate_response_format(response_format: str) -> str:
    value = (response_format or "url").strip().lower()
    if value not in {"url", "b64_json"}:
        raise ValidationError(
            "response_format must be one of ['url', 'b64_json']",
            param="response_format",
        )
    return value


def _absolute_image_url(value: str) -> str:
    if not value:
        return ""
    return resolve_download_url(value)[0]


def _normalise_blob(blob_b64: str) -> str:
    value = (blob_b64 or "").strip()
    if value.startswith("data:"):
        _, _, value = value.partition(",")
    return value


async def _download_image(token: str, url: str) -> tuple[bytes, str]:
    try:
        stream, content_type = await download_asset(token, url)
        chunks = [chunk async for chunk in stream]
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"Imagine image download failed: {exc}") from exc
    return b"".join(chunks), (content_type or infer_content_type(url) or "image/jpeg")


async def cache_generated_image(
    *,
    token: str,
    url: str,
    blob_b64: str | None,
    image_id: str,
) -> tuple[bytes | None, str, bool]:
    """Persist every completed Imagine image in the local media cache.

    The OpenAI ``url`` response remains the upstream public URL, but the same
    bytes are retained under ``data/files/images`` so the admin cache page has
    an actual record for each generation.  Cache persistence is best-effort:
    a disk or download failure must not turn a completed upstream generation
    into an API failure.
    """
    raw_blob = _normalise_blob(blob_b64 or "")
    absolute_url = _absolute_image_url(url)
    raw: bytes | None = None
    mime = infer_content_type(absolute_url) or "image/jpeg"

    try:
        if raw_blob:
            raw = base64.b64decode(raw_blob, validate=True)
        elif absolute_url:
            raw, mime = await _download_image(token, absolute_url)
        else:
            logger.warning("Imagine cache skipped: image_id={} has no asset", image_id)
            return None, mime, False
    except Exception as exc:
        logger.warning(
            "Imagine cache download failed: image_id={} error_type={} error={}",
            image_id,
            type(exc).__name__,
            exc,
        )
        return None, mime, False

    if not raw:
        logger.warning("Imagine cache skipped: image_id={} has an empty asset", image_id)
        return None, mime, False

    try:
        await asyncio.to_thread(save_local_image, raw, mime, image_id)
    except Exception as exc:
        logger.warning(
            "Imagine cache write failed: image_id={} error_type={} error={}",
            image_id,
            type(exc).__name__,
            exc,
        )
        return raw, mime, False
    return raw, mime, True


async def _resolve_output(
    *,
    token: str,
    url: str,
    blob_b64: str | None,
    image_id: str,
    response_format: str,
    request_base_url: str | None,
) -> _ImageOutput:
    fmt = _validate_response_format(response_format)
    absolute_url = _absolute_image_url(url)
    raw_blob = _normalise_blob(blob_b64 or "")
    cached_raw, cached_mime, cached = await cache_generated_image(
        token=token,
        url=url,
        blob_b64=blob_b64,
        image_id=image_id,
    )

    if fmt == "url":
        if not cached:
            raise UpstreamError("Imagine image could not be stored for local relay")
        local_url = local_image_url(image_id, request_base_url)
        return _ImageOutput(local_url, f"![image]({local_url})")

    if raw_blob:
        try:
            base64.b64decode(raw_blob, validate=True)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise UpstreamError(f"Imagine returned an invalid image blob: {exc}") from exc
        mime = cached_mime or infer_content_type(absolute_url) or "image/jpeg"
        return _ImageOutput(raw_blob, f"![image](data:{mime};base64,{raw_blob})")

    if not absolute_url:
        raise UpstreamError("Imagine returned an image without a URL or image blob")
    if cached_raw is None:
        raise UpstreamError("Imagine image download failed while preparing b64_json output")
    encoded = base64.b64encode(cached_raw).decode("ascii")
    return _ImageOutput(encoded, f"![image](data:{cached_mime};base64,{encoded})")


async def _reserve_image_account(model: str):
    from app.dataplane.account import _directory as account_directory

    if account_directory is None:
        raise RateLimitError("Account directory not initialised")

    spec = resolve_model(model)
    account = await account_directory.reserve_any(spec.pool_candidates())
    if account is None:
        raise RateLimitError("No available accounts for this Imagine mode")
    return spec, account_directory, account


async def _feedback_failure(directory, token: str, mode_id: int, exc: BaseException) -> None:
    """Only quarantine credentials for actual auth failures.

    Imagine has an independent quota; generic image failures must not consume
    the chat-mode quota window.
    """
    kind = _feedback_kind(exc)
    if kind in (FeedbackKind.UNAUTHORIZED, FeedbackKind.FORBIDDEN):
        await directory.feedback(token, kind, mode_id)


async def _collect_images(
    *,
    model: str,
    prompt: str,
    n: int,
    aspect_ratio: str,
    response_format: str,
    request_base_url: str | None,
    reference_images: list[dict[str, str]] | None = None,
) -> list[_ImageOutput]:
    spec, directory, account = await _reserve_image_account(model)
    token = account.token
    enable_pro = is_quality_model(model)
    enable_nsfw = get_config().get_bool("features.enable_nsfw", True)
    outputs: list[_ImageOutput] = []
    seen: set[str] = set()
    failure: BaseException | None = None

    try:
        if reference_images:
            cfg = get_config()
            if not cfg.get_bool("video.browser_enabled", False):
                raise UpstreamError("Reference images require the CloakBrowser bridge")
            endpoint = cfg.get_str(
                "video.browser_endpoint", "http://host.docker.internal:8765"
            ).rstrip("/")
            bridge_key = cfg.get_str("app.api_key", "")
            timeout_s = max(
                cfg.get_float("image.timeout", 60.0),
                cfg.get_float("video.browser_timeout", 420.0),
            )
            payload = {
                "token": token,
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "quality": "quality" if enable_pro else "speed",
                "n": n,
                "reference_images": reference_images,
            }
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=timeout_s)
                ) as session:
                    async with session.post(
                        f"{endpoint}/v1/image",
                        json=payload,
                        headers={"X-Bridge-Key": bridge_key},
                    ) as response:
                        raw = await response.read()
                        if response.status != 200:
                            raise UpstreamError(
                                f"CloakBrowser image bridge returned {response.status}",
                                status=response.status,
                                body=raw.decode("utf-8", "replace")[:1000],
                            )
            except UpstreamError:
                raise
            except Exception as exc:
                raise UpstreamError(f"CloakBrowser image bridge failed: {exc}") from exc
            try:
                result = orjson.loads(raw)
            except Exception as exc:
                raise UpstreamError("CloakBrowser image bridge returned invalid JSON") from exc
            artifacts = result.get("images")
            if not isinstance(artifacts, list) or not artifacts:
                raise UpstreamError("CloakBrowser image bridge returned no images")
            for index, artifact in enumerate(artifacts):
                if not isinstance(artifact, dict) or not artifact.get("url"):
                    continue
                image_id = str(
                    artifact.get("id")
                    or result.get("post_id")
                    or f"ref-{uuid.uuid4().hex}-{index}"
                )
                outputs.append(
                    await _resolve_output(
                        token=token,
                        url=str(artifact["url"]),
                        blob_b64=None,
                        image_id=image_id,
                        response_format=response_format,
                        request_base_url=request_base_url,
                    )
                )
            if not outputs:
                raise UpstreamError("CloakBrowser image bridge returned no usable images")
            return outputs

        async for event in stream_images(
            token,
            prompt,
            aspect_ratio=aspect_ratio,
            n=n,
            enable_nsfw=enable_nsfw,
            enable_pro=enable_pro,
        ):
            event_type = event.get("type")
            if event_type == "error":
                raise UpstreamError(
                    f"Imagine {('quality' if enable_pro else 'speed')} failed: "
                    f"{event.get('error', 'unknown upstream error')}"
                )
            if event_type == "moderated" or not event.get("is_final"):
                continue

            image_key = str(event.get("image_id") or event.get("url") or len(outputs))
            if image_key in seen:
                continue
            seen.add(image_key)
            outputs.append(
                await _resolve_output(
                    token=token,
                    url=str(event.get("url") or ""),
                    blob_b64=event.get("blob") or None,
                    image_id=image_key,
                    response_format=response_format,
                    request_base_url=request_base_url,
                )
            )

        if not outputs:
            raise UpstreamError("Imagine returned no completed images")
        return outputs
    except BaseException as exc:
        failure = exc
        raise
    finally:
        await directory.release(account)
        if failure is not None:
            await _feedback_failure(directory, token, int(spec.mode_id), failure)


async def _stream_chat_images(
    *,
    model: str,
    prompt: str,
    n: int,
    aspect_ratio: str,
    response_format: str,
    request_base_url: str | None,
    reference_images: list[dict[str, str]] | None = None,
) -> AsyncGenerator[str, None]:
    response_id = make_response_id()
    images = await _collect_images(
        model=model,
        prompt=prompt,
        n=n,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        request_base_url=request_base_url,
        reference_images=reference_images,
    )
    for image in images:
        chunk = make_stream_chunk(response_id, model, image.markdown_value)
        yield f"data: {orjson.dumps(chunk).decode()}\n\n"
    final = make_stream_chunk(response_id, model, "", is_final=True)
    yield f"data: {orjson.dumps(final).decode()}\n\n"
    yield "data: [DONE]\n\n"


async def generate(
    *,
    model: str,
    prompt: str,
    n: int = 1,
    size: str = "1024x1024",
    response_format: str = "url",
    stream: bool = False,
    chat_format: bool = False,
    request_base_url: str | None = None,
    reference_images: list[dict[str, str]] | None = None,
) -> dict | AsyncGenerator[str, None]:
    """Generate through the two current Grok Imagine modes.

    ``grok-imagine-speed`` maps to ``enable_pro=false`` and
    ``grok-imagine-quality`` maps to ``enable_pro=true``.
    """
    spec = resolve_model(model)
    if not spec.is_image() or model not in {_SPEED_MODEL, _QUALITY_MODEL}:
        raise ValidationError(f"Model {model!r} is not a supported Imagine model", param="model")
    if not prompt or not prompt.strip():
        raise ValidationError("prompt cannot be empty", param="prompt")
    if not 1 <= n <= max_images_for(model):
        raise ValidationError(
            f"n must be between 1 and {max_images_for(model)} for model {model!r}",
            param="n",
        )

    fmt = _validate_response_format(response_format)
    aspect_ratio = resolve_aspect_ratio(size)
    if stream:
        return _stream_chat_images(
            model=model,
            prompt=prompt,
            n=n,
            aspect_ratio=aspect_ratio,
            response_format=fmt,
            request_base_url=request_base_url,
            reference_images=reference_images,
        )

    images = await _collect_images(
        model=model,
        prompt=prompt,
        n=n,
        aspect_ratio=aspect_ratio,
        response_format=fmt,
        request_base_url=request_base_url,
        reference_images=reference_images,
    )
    if chat_format:
        return make_chat_response(
            model,
            "\n\n".join(image.markdown_value for image in images),
            prompt_content=prompt,
        )
    key = "b64_json" if fmt == "b64_json" else "url"
    return {"created": int(time.time()), "data": [{key: image.api_value} for image in images]}


__all__ = [
    "cache_generated_image",
    "generate",
    "is_quality_model",
    "max_images_for",
    "resolve_aspect_ratio",
]
