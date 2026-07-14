"""OpenAI-compatible API router (/v1/*)."""

from typing import AsyncGenerator, AsyncIterable

import orjson
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from app.control.account.state_machine import is_manageable
from app.platform.auth.middleware import verify_api_key
from app.platform.errors import AppError, ErrorKind, ValidationError
from app.platform.logging.logger import logger
from app.platform.storage import image_files_dir
from app.control.model import registry as model_registry
from app.control.model.spec import ModelSpec
from app.control.account.quota_defaults import supports_mode
from .schemas import (
    ChatCompletionRequest,
    ImageGenerationRequest,
    ImageConfig,
    ResponsesCreateRequest,
    VideoConfig,
)
from .chat import completions as chat_completions

router = APIRouter(prefix="/v1")
_POOL_ID_TO_NAME = {0: "basic", 1: "super", 2: "heavy"}
_TAG_MODELS = "OpenAI - Models"
_TAG_CHAT = "OpenAI - Chat"
_TAG_RESPONSES = "OpenAI - Responses"
_TAG_IMAGES = "OpenAI - Images"
_TAG_VIDEOS = "OpenAI - Videos"


async def _available_pools(request: Request) -> frozenset[str]:
    repo = getattr(request.app.state, "repository", None)
    if repo is None:
        return frozenset()

    snapshot = await repo.runtime_snapshot()
    pools = {record.pool for record in snapshot.items if is_manageable(record)}
    return frozenset(pools)


def _model_available_for_pools(spec: ModelSpec, pools: frozenset[str]) -> bool:
    if not spec.enabled:
        return False
    for pool_id in spec.pool_candidates():
        pool = _POOL_ID_TO_NAME[pool_id]
        if pool in pools and supports_mode(pool, int(spec.mode_id)):
            return True
    return False


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------


@router.get("/models", tags=[_TAG_MODELS], dependencies=[Depends(verify_api_key)])
async def list_models(request: Request):
    import time

    pools = await _available_pools(request)
    models = [
        {
            "id": m.model_name,
            "object": "model",
            "created": int(time.time()),
            "owned_by": "xai",
            "name": m.public_name,
        }
        for m in model_registry.list_enabled()
        if _model_available_for_pools(m, pools)
    ]
    return JSONResponse({"object": "list", "data": models})


@router.get(
    "/models/{model_id}", tags=[_TAG_MODELS], dependencies=[Depends(verify_api_key)]
)
async def get_model_endpoint(model_id: str, request: Request):
    import time

    spec = model_registry.get(model_id)
    pools = await _available_pools(request)
    if spec is None or not _model_available_for_pools(spec, pools):
        return JSONResponse(
            {
                "error": {
                    "message": f"Model {model_id!r} not found",
                    "type": "invalid_request_error",
                }
            },
            status_code=404,
        )
    return JSONResponse(
        {
            "id": spec.model_name,
            "object": "model",
            "created": int(time.time()),
            "owned_by": "xai",
            "name": spec.public_name,
        }
    )


# ---------------------------------------------------------------------------
# SSE streaming helpers
# ---------------------------------------------------------------------------


async def _safe_sse(stream: AsyncIterable[str]) -> AsyncGenerator[str, None]:
    """Wrap an SSE stream, converting exceptions to in-band error events."""
    try:
        async for chunk in stream:
            yield chunk
    except AppError as exc:
        payload = orjson.dumps({"error": exc.to_dict()["error"]}).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"
    except Exception as exc:
        payload = orjson.dumps(
            {"error": {"message": str(exc), "type": "server_error"}}
        ).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"


_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive"}


# ---------------------------------------------------------------------------
# /v1/chat/completions
# ---------------------------------------------------------------------------

_VALID_ROLES = {"developer", "system", "user", "assistant", "tool"}
_USER_BLOCK_TYPES = {"text", "image_url", "input_audio", "file"}
_ALLOWED_SIZES = {"1280x720", "720x1280", "1792x1024", "1024x1792", "1024x1024"}
_EFFORT_VALUES = {"none", "minimal", "low", "medium", "high", "xhigh"}

def _validate_chat(req: ChatCompletionRequest) -> None:
    from app.platform.errors import ValidationError

    spec = model_registry.get(req.model)
    if spec is None or not spec.enabled:
        raise ValidationError(
            f"Model {req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    if not req.messages:
        raise ValidationError("messages cannot be empty", param="messages")
    for i, msg in enumerate(req.messages):
        if msg.role not in _VALID_ROLES:
            raise ValidationError(
                f"role must be one of {sorted(_VALID_ROLES)}",
                param=f"messages.{i}.role",
            )
    if req.temperature is not None and not (0 <= req.temperature <= 2):
        raise ValidationError(
            "temperature must be between 0 and 2", param="temperature"
        )
    if req.top_p is not None and not (0 <= req.top_p <= 1):
        raise ValidationError("top_p must be between 0 and 1", param="top_p")
    if req.reasoning_effort is not None and req.reasoning_effort not in _EFFORT_VALUES:
        raise ValidationError(
            f"reasoning_effort must be one of {sorted(_EFFORT_VALUES)}",
            param="reasoning_effort",
        )


@router.post(
    "/chat/completions", tags=[_TAG_CHAT], dependencies=[Depends(verify_api_key)]
)
async def chat_completions_endpoint(req: ChatCompletionRequest, request: Request):
    _validate_chat(req)
    from app.platform.config.snapshot import get_config

    cfg = get_config()
    is_stream = (
        req.stream if req.stream is not None else cfg.get_bool("features.stream", True)
    )

    spec = model_registry.get(req.model)
    if spec is None:
        raise ValidationError(
            f"Model {req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    messages = [m.model_dump(exclude_none=True) for m in req.messages]

    try:
        # Dispatch by model capability.
        if spec.is_image():
            from .images import generate as img_gen
            from .reference_images import MAX_IMAGE_REFERENCES, normalize_reference_images

            cfg = req.image_config or ImageConfig()
            size = cfg.size or "1024x1024"
            fmt = cfg.response_format or "url"
            n = cfg.n or 1
            # Extract prompt from last user message.
            prompt = next(
                (
                    m.content
                    for m in reversed(req.messages)
                    if m.role == "user"
                    and isinstance(m.content, str)
                    and m.content.strip()
                ),
                "",
            )
            result = await img_gen(
                model=req.model,
                prompt=prompt or "",
                n=n,
                size=size,
                response_format=fmt,
                stream=is_stream,
                chat_format=True,
                request_base_url=str(request.base_url).rstrip("/"),
                reference_images=await normalize_reference_images(
                    cfg.reference_images,
                    max_count=MAX_IMAGE_REFERENCES,
                ),
            )

        elif spec.is_video():
            from .video import completions as video_completions
            from .reference_images import MAX_VIDEO_REFERENCES, normalize_reference_images

            video_cfg = req.video_config or VideoConfig()
            result = await video_completions(
                model=req.model,
                messages=messages,
                stream=is_stream,
                seconds=video_cfg.seconds or 6,
                size=video_cfg.size or "9:16",
                aspect_ratio=video_cfg.aspect_ratio,
                request_base_url=str(request.base_url).rstrip("/"),
                reference_images=await normalize_reference_images(
                    video_cfg.reference_images,
                    max_count=MAX_VIDEO_REFERENCES,
                ),
            )

        else:
            # reasoning_effort=None → config default; "none" → off; otherwise → on.
            if req.reasoning_effort is None:
                emit_think: bool | None = None
            else:
                emit_think = req.reasoning_effort != "none"
            result = await chat_completions(
                model=req.model,
                messages=messages,
                stream=is_stream,
                emit_think=emit_think,
                tools=req.tools,
                tool_choice=req.tool_choice,
                temperature=req.temperature or 0.8,
                top_p=req.top_p or 0.95,
            )

    except AppError:
        raise
    except Exception as exc:
        logger.exception(
            "chat completions endpoint failed: model={} stream={} error={}",
            req.model,
            is_stream,
            exc,
        )
        if is_stream:
            _err_msg = str(
                exc
            )  # capture before Python clears the except-scope variable

            async def _err_stream():
                payload = orjson.dumps(
                    {"error": {"message": _err_msg, "type": "server_error"}}
                ).decode()
                yield f"event: error\ndata: {payload}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                _err_stream(), media_type="text/event-stream", headers=_SSE_HEADERS
            )
        raise

    if isinstance(result, dict):
        return JSONResponse(result)
    return StreamingResponse(
        _safe_sse(result), media_type="text/event-stream", headers=_SSE_HEADERS
    )


# ---------------------------------------------------------------------------
# /v1/responses  (OpenAI Responses API)
# ---------------------------------------------------------------------------


async def _safe_sse_responses(stream) -> AsyncGenerator[str, None]:
    """SSE wrapper that converts errors to Responses API error events."""
    try:
        async for chunk in stream:
            yield chunk
    except Exception as exc:
        from app.platform.errors import AppError

        if isinstance(exc, AppError):
            err = exc.to_dict()["error"]
        else:
            err = {
                "message": str(exc),
                "type": "server_error",
                "code": None,
                "param": None,
            }
        payload = orjson.dumps({"type": "error", **err}).decode()
        yield f"event: error\ndata: {payload}\n\n"
        yield "data: [DONE]\n\n"


@router.post(
    "/responses", tags=[_TAG_RESPONSES], dependencies=[Depends(verify_api_key)]
)
async def responses_endpoint(req: ResponsesCreateRequest):
    from app.platform.config.snapshot import get_config
    from app.platform.errors import ValidationError as _ValidationError

    spec = model_registry.get(req.model)
    if spec is None or not spec.enabled:
        raise _ValidationError(
            f"Model {req.model!r} does not exist or you do not have access to it.",
            param="model",
            code="model_not_found",
        )
    if not spec.is_chat():
        raise _ValidationError(
            f"Model {req.model!r} is only available through /v1/images/generations or /v1/chat/completions.",
            param="model",
            code="model_not_supported",
        )
    if not req.input:
        raise _ValidationError("input cannot be empty", param="input")

    cfg = get_config()
    is_stream = (
        req.stream if req.stream is not None else cfg.get_bool("features.stream", True)
    )

    # Map reasoning param → emit_think flag.
    # reasoning=None → use config; reasoning.effort="none" → off; otherwise on.
    if req.reasoning is None:
        emit_think = cfg.get_bool("features.thinking", True)
    elif isinstance(req.reasoning, dict) and req.reasoning.get("effort") == "none":
        emit_think = False
    else:
        emit_think = True

    from .responses import create as responses_create

    result = await responses_create(
        model=req.model,
        input_val=req.input,
        instructions=req.instructions,
        stream=is_stream,
        emit_think=emit_think,
        temperature=req.temperature or 0.8,
        top_p=req.top_p or 0.95,
        tools=req.tools or None,
        tool_choice=req.tool_choice,
    )

    if isinstance(result, dict):
        return JSONResponse(result)
    return StreamingResponse(
        _safe_sse_responses(result),
        media_type = "text/event-stream",
        headers    = _SSE_HEADERS,
    )


# ---------------------------------------------------------------------------
# /v1/images/generations (standalone image endpoint)
# ---------------------------------------------------------------------------


@router.post(
    "/images/generations", tags=[_TAG_IMAGES], dependencies=[Depends(verify_api_key)]
)
async def image_generations(request: Request):
    from pydantic import ValidationError as PydanticValidationError
    from .reference_images import MAX_IMAGE_REFERENCES, normalize_reference_images

    payload = await _media_request_payload(request)
    try:
        req = ImageGenerationRequest.model_validate(payload)
    except PydanticValidationError as exc:
        raise ValidationError(str(exc)) from exc
    spec = model_registry.get(req.model)
    if spec is None or not spec.enabled or not spec.is_image():
        raise ValidationError(
            f"Model {req.model!r} is not an image model", param="model"
        )

    from .images import generate as img_gen

    result = await img_gen(
        model=req.model,
        prompt=req.prompt,
        n=req.n or 1,
        size=req.size or "1024x1024",
        response_format=req.response_format or "url",
        stream=False,
        chat_format=False,
        request_base_url=str(request.base_url).rstrip("/"),
        reference_images=await normalize_reference_images(
            req.reference_images,
            max_count=MAX_IMAGE_REFERENCES,
        ),
    )
    return JSONResponse(result)


@router.get("/images/{image_id}", tags=[_TAG_IMAGES])
async def serve_cached_image(image_id: str):
    """Serve a completed Imagine asset from this gateway's local cache."""
    import re

    if not re.fullmatch(r"[0-9A-Za-z_-]{1,128}", image_id):
        raise ValidationError("Invalid image ID", param="image_id")

    for suffix, mime in (
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".png", "image/png"),
        (".webp", "image/webp"),
        (".gif", "image/gif"),
        (".bmp", "image/bmp"),
    ):
        path = image_files_dir() / f"{image_id}{suffix}"
        if path.is_file():
            return FileResponse(
                path,
                media_type=mime,
                headers={"Cache-Control": "private, max-age=86400"},
            )

    raise AppError(
        f"Image {image_id!r} not found",
        kind=ErrorKind.VALIDATION,
        code="image_not_found",
        status=404,
    )


@router.get("/files/image", include_in_schema=False)
async def serve_cached_image_compat(
    id: str = Query(..., description="Cached image ID"),
):
    """Compatibility alias for clients using the former local-image path."""
    return await serve_cached_image(id)


# ---------------------------------------------------------------------------
# /v1/videos (current Grok Imagine asynchronous video endpoint)
# ---------------------------------------------------------------------------


async def _media_request_payload(request: Request) -> dict:
    """Accept both OpenAI-style multipart form data and JSON."""
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValidationError("request body must be an object")
        if not payload.get("reference_images"):
            for alias in ("reference_image", "input_reference"):
                if payload.get(alias):
                    payload["reference_images"] = payload[alias]
                    break
        return payload
    try:
        form = await request.form()
    except Exception as exc:
        raise ValidationError(
            "request body must be JSON or multipart/form-data"
        ) from exc
    payload: dict = {}
    references = []
    reference_keys = {
        "reference_images",
        "reference_images[]",
        "reference_image",
        "input_reference",
    }
    for key, value in form.multi_items():
        if key in reference_keys:
            references.append(value)
        else:
            payload[key] = value
    if references:
        payload["reference_images"] = references
    return payload


@router.post(
    "/videos", tags=[_TAG_VIDEOS], dependencies=[Depends(verify_api_key)]
)
async def video_generations(request: Request):
    from .video import create_video
    from .reference_images import MAX_VIDEO_REFERENCES, normalize_reference_images

    payload = await _media_request_payload(request)
    result = await create_video(
        model=str(payload.get("model") or "grok-imagine-video-480p"),
        prompt=str(payload.get("prompt") or ""),
        seconds=payload.get("seconds", 6),
        size=str(payload.get("size") or "9:16"),
        aspect_ratio=(
            str(payload["aspect_ratio"]) if payload.get("aspect_ratio") else None
        ),
        resolution_name=(
            str(payload["resolution_name"])
            if payload.get("resolution_name")
            else None
        ),
        request_base_url=str(request.base_url).rstrip("/"),
        reference_images=await normalize_reference_images(
            payload.get("reference_images"),
            max_count=MAX_VIDEO_REFERENCES,
        ),
    )
    return JSONResponse(result)


@router.get(
    "/videos/{video_id}",
    tags=[_TAG_VIDEOS],
    dependencies=[Depends(verify_api_key)],
)
async def retrieve_video(video_id: str):
    from .video import retrieve

    return JSONResponse(await retrieve(video_id))


@router.get("/videos/{video_id}/content", tags=[_TAG_VIDEOS])
async def serve_cached_video(video_id: str):
    """Relay a completed video through this server without exposing its CDN URL."""
    from .video import content_path

    path = await content_path(video_id)
    return FileResponse(
        path,
        media_type="video/mp4",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/files/video", include_in_schema=False)
async def serve_cached_video_compat(
    id: str = Query(..., description="Cached video ID"),
):
    """Compatibility alias for clients using the former local-video path."""
    return await serve_cached_video(id)


__all__ = ["router"]
