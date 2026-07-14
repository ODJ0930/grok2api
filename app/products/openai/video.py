"""OpenAI-compatible video generation for the current Grok Imagine surface."""

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Awaitable, Callable

import orjson
import aiohttp

from app.control.account.enums import FeedbackKind
from app.control.model import registry as model_registry
from app.dataplane.proxy import get_proxy_runtime
from app.dataplane.proxy.adapters.headers import build_http_headers
from app.dataplane.proxy.adapters.session import ResettableSession, build_session_kwargs
from app.dataplane.reverse.protocol.xai_assets import resolve_download_url
from app.dataplane.reverse.protocol.xai_chat import classify_line, raise_for_stream_error
from app.dataplane.reverse.protocol.xai_video import (
    VIDEO_ASPECT_RATIOS,
    VIDEO_DURATIONS,
    build_video_request,
    extract_file_attachments,
    extract_streaming_video_response,
)
from app.dataplane.reverse.runtime.endpoint_table import CHAT
from app.dataplane.reverse.transport.assets import download_asset
from app.platform.config.snapshot import get_config
from app.platform.errors import AppError, ErrorKind, RateLimitError, UpstreamError, ValidationError
from app.platform.logging.logger import logger
from app.platform.media_urls import local_video_url
from app.platform.storage import save_local_video, video_files_dir

from ._format import make_chat_response, make_response_id, make_stream_chunk, make_thinking_chunk
from .chat import _feedback_kind


_MODEL_RESOLUTION = {
    "grok-imagine-video-480p": "480p",
    "grok-imagine-video-720p": "720p",
}

_SIZE_RATIOS = {
    "2:3": "2:3",
    "1024x1536": "2:3",
    "1024x1792": "2:3",
    "3:2": "3:2",
    "1536x1024": "3:2",
    "1792x1024": "3:2",
    "1:1": "1:1",
    "1024x1024": "1:1",
    "9:16": "9:16",
    "720x1280": "9:16",
    "16:9": "16:9",
    "1280x720": "16:9",
}

_JOB_TTL_S = 3600


@dataclass(slots=True)
class VideoArtifact:
    url: str
    asset_id: str = ""
    post_id: str = ""
    thumbnail_url: str = ""


@dataclass(slots=True)
class VideoJob:
    id: str
    model: str
    prompt: str
    seconds: int
    aspect_ratio: str
    resolution: str
    created_at: int
    reference_images: list[dict[str, str]] = field(default_factory=list)
    request_base_url: str = ""
    status: str = "queued"
    progress: int = 0
    completed_at: int | None = None
    error: dict[str, Any] | None = None
    content_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "object": "video",
            "created_at": self.created_at,
            "status": self.status,
            "model": self.model,
            "progress": self.progress,
            "prompt": self.prompt,
            "seconds": str(self.seconds),
            "size": self.aspect_ratio,
            "resolution": self.resolution,
            "reference_image_count": len(self.reference_images),
        }
        if self.completed_at is not None:
            payload["completed_at"] = self.completed_at
        if self.error is not None:
            payload["error"] = self.error
        if self.status == "completed":
            payload["url"] = local_video_url(self.id, self.request_base_url)
        return payload


_JOBS: dict[str, VideoJob] = {}
_JOBS_LOCK = asyncio.Lock()
_TASKS: set[asyncio.Task[Any]] = set()


def _start_background(coro) -> None:
    """Keep a strong reference to a video task until it finishes."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def resolution_for_model(model: str) -> str:
    resolution = _MODEL_RESOLUTION.get(model)
    if resolution is None:
        raise ValidationError(f"Model {model!r} is not a video model", param="model")
    return resolution


def resolve_aspect_ratio(size: str | None, aspect_ratio: str | None = None) -> str:
    value = str(aspect_ratio or size or "9:16").strip().lower()
    ratio = _SIZE_RATIOS.get(value)
    if ratio is None:
        raise ValidationError(
            "aspect ratio must be one of [2:3, 3:2, 1:1, 9:16, 16:9]",
            param="aspect_ratio" if aspect_ratio else "size",
        )
    return ratio


def validate_video_duration(seconds: int | str | None) -> int:
    try:
        value = int(seconds if seconds is not None else 6)
    except (TypeError, ValueError) as exc:
        raise ValidationError("seconds must be 6 or 10", param="seconds") from exc
    if value not in VIDEO_DURATIONS:
        raise ValidationError("seconds must be one of [6, 10]", param="seconds")
    return value


async def _stream_video_request(token: str, payload: dict[str, Any], timeout_s: float):
    from app.control.proxy.models import ProxyFeedback, ProxyFeedbackKind, ProxyScope, RequestKind
    from app.dataplane.reverse.transport._proxy_feedback import upstream_feedback

    proxy = await get_proxy_runtime()
    lease = await proxy.acquire(scope=ProxyScope.APP, kind=RequestKind.HTTP)
    headers = build_http_headers(
        token,
        content_type="application/json",
        origin="https://grok.com",
        referer="https://grok.com/imagine",
        lease=lease,
    )
    try:
        async with ResettableSession(**build_session_kwargs(lease=lease)) as session:
            response = await session.post(
                CHAT,
                headers=headers,
                data=orjson.dumps(payload),
                timeout=timeout_s,
                stream=True,
            )
            if response.status_code != 200:
                try:
                    body = (await response.acontent()).decode("utf-8", "replace")[:400]
                except Exception:
                    body = ""
                error = UpstreamError(
                    f"Video upstream returned {response.status_code}",
                    status=response.status_code,
                    body=body,
                )
                await proxy.feedback(lease, upstream_feedback(error))
                raise error
            async for line in response.aiter_lines():
                yield line
        await proxy.feedback(
            lease,
            ProxyFeedback(kind=ProxyFeedbackKind.SUCCESS, status_code=200),
        )
    except UpstreamError:
        raise
    except Exception as exc:
        await proxy.feedback(
            lease,
            ProxyFeedback(kind=ProxyFeedbackKind.TRANSPORT_ERROR),
        )
        raise UpstreamError(f"Video transport failed: {exc}") from exc


async def _collect_video(
    *,
    token: str,
    prompt: str,
    aspect_ratio: str,
    resolution: str,
    seconds: int,
    timeout_s: float,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
) -> VideoArtifact:
    payload = build_video_request(
        prompt=prompt,
        aspect_ratio=aspect_ratio,
        resolution_name=resolution,
        video_length=seconds,
    )
    final_url = ""
    asset_id = ""
    post_id = ""
    thumbnail_url = ""
    moderated = False

    async for line in _stream_video_request(token, payload, timeout_s):
        event_type, data = classify_line(line)
        if event_type == "done":
            break
        if event_type != "data" or not data:
            continue
        try:
            body = orjson.loads(data)
        except Exception:
            continue
        raise_for_stream_error(body)

        stream = extract_streaming_video_response(body)
        if stream is not None:
            try:
                progress = max(0, min(100, int(stream.get("progress") or 0)))
            except (TypeError, ValueError):
                progress = 0
            if progress_cb is not None:
                await progress_cb(progress)
            moderated = moderated or bool(stream.get("moderated"))
            raw_url = stream.get("videoUrl") or stream.get("mediaUrl")
            if isinstance(raw_url, str) and raw_url:
                final_url = resolve_download_url(raw_url)[0]
            raw_asset = stream.get("assetId")
            if isinstance(raw_asset, str) and raw_asset:
                asset_id = raw_asset
            raw_post = stream.get("videoPostId") or stream.get("videoId")
            if isinstance(raw_post, str) and raw_post:
                post_id = raw_post
            raw_thumbnail = stream.get("thumbnailImageUrl") or stream.get("thumbnailUrl")
            if isinstance(raw_thumbnail, str) and raw_thumbnail:
                thumbnail_url = resolve_download_url(raw_thumbnail)[0]

        attachments = extract_file_attachments(body)
        if attachments and not asset_id:
            asset_id = attachments[0]

    if moderated:
        raise UpstreamError("Video generation was moderated")
    if not final_url:
        raise UpstreamError(
            "Video generation returned no final video URL",
            body=f"asset_id={asset_id} post_id={post_id}",
        )
    return VideoArtifact(final_url, asset_id, post_id, thumbnail_url)


async def _collect_video_via_browser(
    *,
    token: str,
    prompt: str,
    aspect_ratio: str,
    resolution: str,
    seconds: int,
    timeout_s: float,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
    reference_images: list[dict[str, str]] | None = None,
) -> VideoArtifact:
    """Generate through the host CloakBrowser bridge when CF blocks raw HTTP."""
    cfg = get_config()
    endpoint = cfg.get_str(
        "video.browser_endpoint", "http://host.docker.internal:8765"
    ).rstrip("/")
    bridge_key = cfg.get_str("app.api_key", "")
    if not endpoint or not bridge_key:
        raise UpstreamError("CloakBrowser bridge is not configured")
    if progress_cb is not None:
        await progress_cb(2)
    request_timeout = max(
        timeout_s,
        cfg.get_float("video.browser_timeout", 420.0),
    )
    payload = {
        "token": token,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
        "seconds": seconds,
        "reference_images": reference_images or [],
    }
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=request_timeout)
        ) as session:
            async with session.post(
                f"{endpoint}/v1/video",
                json=payload,
                headers={"X-Bridge-Key": bridge_key},
            ) as response:
                raw = await response.read()
                if response.status != 200:
                    body = raw.decode("utf-8", "replace")[:1000]
                    raise UpstreamError(
                        f"CloakBrowser bridge returned {response.status}",
                        status=response.status,
                        body=body,
                    )
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"CloakBrowser bridge failed: {exc}") from exc
    try:
        result = orjson.loads(raw)
    except Exception as exc:
        raise UpstreamError("CloakBrowser bridge returned invalid JSON") from exc
    video_url = str(result.get("video_url") or "")
    if not video_url:
        raise UpstreamError("CloakBrowser bridge returned no video URL")
    if progress_cb is not None:
        await progress_cb(95)
    return VideoArtifact(
        url=video_url,
        post_id=str(result.get("post_id") or ""),
        thumbnail_url=str(result.get("thumbnail_url") or ""),
    )


async def _download_and_save(token: str, artifact: VideoArtifact, video_id: str) -> Path:
    try:
        stream, _content_type = await download_asset(token, artifact.url)
        raw = b"".join([chunk async for chunk in stream])
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"Video download failed: {exc}") from exc
    if not raw or raw.lstrip()[:1] in {b"<", b"{"}:
        raise UpstreamError("Video download returned invalid content")
    return await asyncio.to_thread(save_local_video, raw, video_id)


async def _with_video_account(
    model: str,
    runner: Callable[[str, float], Awaitable[Any]],
) -> Any:
    from app.dataplane.account import _directory as directory

    spec = model_registry.get(model)
    if spec is None or not spec.enabled or not spec.is_video():
        raise ValidationError(f"Model {model!r} is not a video model", param="model")
    if directory is None:
        raise RateLimitError("Account directory not initialised")

    account = await directory.reserve_any(spec.pool_candidates())
    if account is None:
        raise RateLimitError("No available accounts for this video model")
    try:
        return await runner(
            account.token,
            get_config().get_float("video.timeout", 300.0),
        )
    except BaseException as exc:
        kind = _feedback_kind(exc)
        if kind in (FeedbackKind.UNAUTHORIZED, FeedbackKind.FORBIDDEN):
            await directory.feedback(account.token, kind, int(spec.mode_id))
        raise
    finally:
        await directory.release(account)


async def generate_and_cache(
    *,
    model: str,
    prompt: str,
    seconds: int,
    aspect_ratio: str,
    video_id: str,
    progress_cb: Callable[[int], Awaitable[None]] | None = None,
    reference_images: list[dict[str, str]] | None = None,
) -> Path:
    resolution = resolution_for_model(model)

    async def _runner(token: str, timeout_s: float) -> Path:
        # Keep the lightweight direct transport as the default, just like text and
        # text-to-image. Operators can switch to the Grok Imagine UI bridge after
        # observing a Cloudflare 403; reference-image jobs always require the UI.
        collector = (
            _collect_video_via_browser
            if get_config().get_bool("video.browser_enabled", False) or reference_images
            else _collect_video
        )
        artifact = await collector(
            token=token,
            prompt=prompt,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            seconds=seconds,
            timeout_s=timeout_s,
            progress_cb=progress_cb,
            **(
                {"reference_images": reference_images}
                if collector is _collect_video_via_browser
                else {}
            ),
        )
        return await _download_and_save(token, artifact, video_id)

    return await _with_video_account(model, _runner)


async def _expire_job(video_id: str) -> None:
    await asyncio.sleep(_JOB_TTL_S)
    async with _JOBS_LOCK:
        _JOBS.pop(video_id, None)


async def _run_job(job: VideoJob) -> None:
    try:
        async with _JOBS_LOCK:
            job.status = "in_progress"
            job.progress = 1

        async def _progress(value: int) -> None:
            async with _JOBS_LOCK:
                job.progress = max(job.progress, max(1, min(99, value)))

        path = await generate_and_cache(
            model=job.model,
            prompt=job.prompt,
            seconds=job.seconds,
            aspect_ratio=job.aspect_ratio,
            video_id=job.id,
            progress_cb=_progress,
            reference_images=job.reference_images,
        )
        async with _JOBS_LOCK:
            job.content_path = str(path)
            job.progress = 100
            job.status = "completed"
            job.completed_at = int(time.time())
    except Exception as exc:
        logger.exception("video generation failed: video_id={} error={}", job.id, exc)
        async with _JOBS_LOCK:
            job.status = "failed"
            job.error = {"code": "video_generation_failed", "message": str(exc)}


async def create_video(
    *,
    model: str,
    prompt: str,
    seconds: int | str | None = 6,
    size: str | None = None,
    aspect_ratio: str | None = None,
    resolution_name: str | None = None,
    request_base_url: str | None = None,
    reference_images: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    resolution = resolution_for_model(model)
    if resolution_name and str(resolution_name).strip().lower() != resolution:
        raise ValidationError(
            f"model {model!r} always uses {resolution}",
            param="resolution_name",
        )
    cleaned_prompt = str(prompt or "").strip()
    if not cleaned_prompt:
        raise ValidationError("prompt cannot be empty", param="prompt")
    duration = validate_video_duration(seconds)
    ratio = resolve_aspect_ratio(size, aspect_ratio)

    job = VideoJob(
        id=f"video_{uuid.uuid4().hex}",
        model=model,
        prompt=cleaned_prompt,
        seconds=duration,
        aspect_ratio=ratio,
        resolution=resolution,
        created_at=int(time.time()),
        reference_images=list(reference_images or []),
        request_base_url=str(request_base_url or "").rstrip("/"),
    )
    async with _JOBS_LOCK:
        _JOBS[job.id] = job
    _start_background(_run_job(job))
    _start_background(_expire_job(job.id))
    return job.to_dict()


async def retrieve(video_id: str) -> dict[str, Any]:
    async with _JOBS_LOCK:
        job = _JOBS.get(video_id)
        if job is None:
            raise AppError(
                f"Video {video_id!r} not found",
                kind=ErrorKind.VALIDATION,
                code="video_not_found",
                status=404,
            )
        return job.to_dict()


async def content_path(video_id: str) -> Path:
    import re

    if not re.fullmatch(r"[0-9A-Za-z_-]{1,128}", video_id):
        raise ValidationError("Invalid video ID", param="video_id")
    async with _JOBS_LOCK:
        job = _JOBS.get(video_id)
        if job is None:
            path = video_files_dir() / f"{video_id}.mp4"
        elif job.status != "completed" or not job.content_path:
            raise AppError(
                "Video content is not ready yet",
                kind=ErrorKind.VALIDATION,
                code="video_not_ready",
                status=409,
            )
        else:
            path = Path(job.content_path)
    if not path.is_file():
        raise AppError(
            f"Video {video_id!r} not found",
            kind=ErrorKind.VALIDATION,
            code="video_not_found",
            status=404,
        )
    return path


def _prompt_from_messages(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(item.get("text") or "").strip()
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            prompt = " ".join(part for part in parts if part)
            if prompt:
                return prompt
    raise ValidationError("Video prompt cannot be empty", param="messages")


async def completions(
    *,
    model: str,
    messages: list[dict[str, Any]],
    stream: bool = False,
    seconds: int = 6,
    size: str = "9:16",
    aspect_ratio: str | None = None,
    request_base_url: str | None = None,
    reference_images: list[dict[str, str]] | None = None,
) -> dict[str, Any] | AsyncGenerator[str, None]:
    prompt = _prompt_from_messages(messages)
    duration = validate_video_duration(seconds)
    ratio = resolve_aspect_ratio(size, aspect_ratio)
    video_id = f"video_{uuid.uuid4().hex}"
    response_id = make_response_id()

    async def _run(progress_cb=None) -> str:
        await generate_and_cache(
            model=model,
            prompt=prompt,
            seconds=duration,
            aspect_ratio=ratio,
            video_id=video_id,
            progress_cb=progress_cb,
            reference_images=reference_images,
        )
        return local_video_url(video_id, request_base_url)

    if stream:
        async def _sse():
            queue: asyncio.Queue[int] = asyncio.Queue()

            async def _progress(value: int) -> None:
                await queue.put(value)

            task = asyncio.create_task(_run(_progress))
            last = -1
            while not task.done() or not queue.empty():
                try:
                    progress = await asyncio.wait_for(queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                if progress > last:
                    last = progress
                    chunk = make_thinking_chunk(response_id, model, f"视频生成中 {progress}%\n")
                    yield f"data: {orjson.dumps(chunk).decode()}\n\n"
            url = await task
            chunk = make_stream_chunk(response_id, model, f"[video]({url})")
            yield f"data: {orjson.dumps(chunk).decode()}\n\n"
            final = make_stream_chunk(response_id, model, "", is_final=True)
            yield f"data: {orjson.dumps(final).decode()}\n\n"
            yield "data: [DONE]\n\n"

        return _sse()

    url = await _run()
    return make_chat_response(
        model,
        f"[video]({url})",
        prompt_content=prompt,
        response_id=response_id,
    )


__all__ = [
    "VIDEO_ASPECT_RATIOS",
    "content_path",
    "create_video",
    "completions",
    "resolution_for_model",
    "resolve_aspect_ratio",
    "retrieve",
    "validate_video_duration",
]
