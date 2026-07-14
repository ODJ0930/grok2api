"""Current Grok web model surface.

The public API deliberately mirrors the modes currently returned by
``POST /rest/modes``.  Grok's web application does not expose a separate
``grok-4.5`` mode identifier: its ``auto``, ``fast``, ``expert`` and ``heavy``
modes are the four Grok 4.5 routes.  Keep the public names descriptive while
sending only those server-issued mode IDs upstream.

Imagine mirrors the controls available at ``/imagine``: speed/quality images
and 480p/720p video generation.  Legacy console and image-edit aliases remain
out of the public registry.
"""

from .enums import Capability, ModeId, Tier
from .spec import ModelSpec


# fmt: off
MODELS: tuple[ModelSpec, ...] = (
    # Grok 4.5 web modes -------------------------------------------------------
    ModelSpec("grok-4.5",        ModeId.AUTO,   Tier.SUPER, Capability.CHAT, True, "Grok 4.5"),
    ModelSpec("grok-4.5-fast",   ModeId.FAST,   Tier.BASIC, Capability.CHAT, True, "Grok 4.5 Fast"),
    ModelSpec("grok-4.5-expert", ModeId.EXPERT, Tier.SUPER, Capability.CHAT, True, "Grok 4.5 Expert"),
    ModelSpec("grok-4.5-heavy",  ModeId.HEAVY,  Tier.HEAVY, Capability.CHAT, True, "Grok 4.5 Heavy"),

    # Grok Imagine /imagine ---------------------------------------------------
    ModelSpec("grok-imagine-speed",   ModeId.FAST, Tier.BASIC, Capability.IMAGE, True, "Grok Imagine Speed"),
    ModelSpec("grok-imagine-quality", ModeId.AUTO, Tier.SUPER, Capability.IMAGE, True, "Grok Imagine Quality"),

    # One public video model per resolution exposed by the current Imagine UI.
    ModelSpec("grok-imagine-video-480p", ModeId.FAST, Tier.BASIC, Capability.VIDEO, True, "Grok Imagine Video 480p"),
    ModelSpec("grok-imagine-video-720p", ModeId.AUTO, Tier.SUPER, Capability.VIDEO, True, "Grok Imagine Video 720p"),
)
# fmt: on


_BY_NAME: dict[str, ModelSpec] = {model.model_name: model for model in MODELS}


def get(model_name: str) -> ModelSpec | None:
    """Return the registered model named *model_name*, if any."""
    return _BY_NAME.get(model_name)


def resolve(model_name: str) -> ModelSpec:
    """Return a model specification or raise for an unknown public model."""
    spec = get(model_name)
    if spec is None:
        raise ValueError(f"Unknown model: {model_name!r}")
    return spec


def list_enabled() -> list[ModelSpec]:
    """Return the complete, intentionally small public model surface."""
    return [model for model in MODELS if model.enabled]


def list_by_capability(cap: Capability) -> list[ModelSpec]:
    return [
        model for model in MODELS
        if model.enabled and bool(model.capability & cap)
    ]


__all__ = ["MODELS", "get", "resolve", "list_enabled", "list_by_capability"]
