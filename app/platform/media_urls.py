"""URLs for media that must be served by this gateway, never upstream CDNs."""

from urllib.parse import quote

from app.platform.config.snapshot import get_config


def local_image_url(image_id: str, request_base_url: str | None = None) -> str:
    """Return this gateway's URL for a cached image.

    ``app.app_url`` is authoritative for public deployments.  When it is not
    configured, the incoming request origin is used; a relative URL is the
    final safe fallback for internal WebUI calls.
    """
    configured = get_config().get_str("app.app_url", "").strip()
    base_url = (configured or request_base_url or "").strip().rstrip("/")
    image_path = f"/v1/images/{quote(str(image_id), safe='')}"
    return f"{base_url}{image_path}" if base_url else image_path


def local_video_url(video_id: str, request_base_url: str | None = None) -> str:
    """Return this gateway's relay URL for a completed cached video."""
    configured = get_config().get_str("app.app_url", "").strip()
    base_url = (configured or request_base_url or "").strip().rstrip("/")
    video_path = f"/v1/videos/{quote(str(video_id), safe='')}/content"
    return f"{base_url}{video_path}" if base_url else video_path


__all__ = ["local_image_url", "local_video_url"]
