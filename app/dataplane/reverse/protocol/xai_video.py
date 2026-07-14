"""Current Grok Imagine video request/response protocol helpers."""

from typing import Any


VIDEO_MODEL_NAME = "imagine-video-gen"
VIDEO_RESOLUTIONS = frozenset({"480p", "720p"})
VIDEO_DURATIONS = frozenset({6, 10})
VIDEO_ASPECT_RATIOS = frozenset({"2:3", "3:2", "1:1", "9:16", "16:9"})


def build_video_request(
    *,
    prompt: str,
    aspect_ratio: str,
    resolution_name: str,
    video_length: int,
    mode: str = "custom",
) -> dict[str, Any]:
    """Build the payload currently emitted by ``grok.com/imagine``.

    The website sends ``imagine-video-gen`` through the app-chat SSE endpoint
    and places all user-selectable controls in ``videoGenModelConfig``.
    """
    return {
        "temporary": True,
        "modelName": VIDEO_MODEL_NAME,
        "message": f"{prompt.strip()} --mode={mode}",
        "fileAttachments": [],
        "enableSideBySide": False,
        "responseMetadata": {
            "experiments": [],
            "modelConfigOverride": {
                "modelMap": {
                    "videoGenModelConfig": {
                        "mode": mode,
                        "aspectRatio": aspect_ratio,
                        "videoLength": video_length,
                        "resolutionName": resolution_name,
                    }
                }
            },
        },
    }


def extract_streaming_video_response(body: dict[str, Any]) -> dict[str, Any] | None:
    """Find a streaming video response in the known SSE envelope shapes."""
    current: Any = body
    for key in ("result", "response"):
        if not isinstance(current, dict):
            break
        current = current.get(key)
    if isinstance(current, dict):
        value = current.get("streamingVideoGenerationResponse")
        if isinstance(value, dict):
            return value

    # Keep compatibility with short-lived upstream envelope variants.
    stack: list[tuple[Any, int]] = [(body, 0)]
    while stack:
        value, depth = stack.pop()
        if not isinstance(value, dict) or depth > 4:
            continue
        direct = value.get("streamingVideoGenerationResponse")
        if isinstance(direct, dict):
            return direct
        stack.extend((child, depth + 1) for child in value.values() if isinstance(child, dict))
    return None


def extract_file_attachments(body: dict[str, Any]) -> list[str]:
    """Extract final asset identifiers from an app-chat model response."""
    current: Any = body
    for key in ("result", "response", "modelResponse"):
        if not isinstance(current, dict):
            return []
        current = current.get(key)
    if not isinstance(current, dict):
        return []
    attachments = current.get("fileAttachments")
    if not isinstance(attachments, list):
        return []
    return [str(item) for item in attachments if isinstance(item, str) and item]


__all__ = [
    "VIDEO_ASPECT_RATIOS",
    "VIDEO_DURATIONS",
    "VIDEO_MODEL_NAME",
    "VIDEO_RESOLUTIONS",
    "build_video_request",
    "extract_file_attachments",
    "extract_streaming_video_response",
]
