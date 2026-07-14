"""Contract tests for the intentionally small Grok 4.5 / Imagine surface."""

import base64
from pathlib import Path
import tomllib
import unittest

from app.control.model.enums import ModeId
from app.control.model.registry import list_enabled, resolve
from app.dataplane.reverse.protocol.xai_image import build_request_message
from app.dataplane.reverse.protocol.xai_video import build_video_request
from app.platform.media_urls import local_image_url, local_video_url
from app.products.openai import images as images_module
from app.products.openai.images import max_images_for, resolve_aspect_ratio
from app.products.openai.reference_images import (
    MAX_IMAGE_REFERENCES,
    MAX_VIDEO_REFERENCES,
    normalize_reference_images,
)
from app.products.openai.video import (
    resolution_for_model,
    resolve_aspect_ratio as resolve_video_aspect_ratio,
    validate_video_duration,
)


class CurrentInterfaceTests(unittest.TestCase):
    def test_cloakbrowser_bridge_is_explicit_opt_in(self):
        root = Path(__file__).resolve().parents[1]
        defaults = tomllib.loads(
            (root / "config.defaults.toml").read_text(encoding="utf-8")
        )
        self.assertFalse(defaults["video"]["browser_enabled"])
        self.assertEqual(
            defaults["video"]["browser_endpoint"],
            "http://host.docker.internal:8765",
        )
        admin_config = (root / "app/statics/admin/config.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("key: 'browser_enabled'", admin_config)
        self.assertIn("showIf: 'video.browser_enabled'", admin_config)

    def test_only_current_public_models_are_registered(self):
        self.assertEqual(
            [model.model_name for model in list_enabled()],
            [
                "grok-4.5",
                "grok-4.5-fast",
                "grok-4.5-expert",
                "grok-4.5-heavy",
                "grok-imagine-speed",
                "grok-imagine-quality",
                "grok-imagine-video-480p",
                "grok-imagine-video-720p",
            ],
        )

    def test_grok_45_public_names_map_to_rest_modes(self):
        self.assertEqual(resolve("grok-4.5").mode_id, ModeId.AUTO)
        self.assertEqual(resolve("grok-4.5-fast").mode_id, ModeId.FAST)
        self.assertEqual(resolve("grok-4.5-expert").mode_id, ModeId.EXPERT)
        self.assertEqual(resolve("grok-4.5-heavy").mode_id, ModeId.HEAVY)

    def test_imagine_speed_payload_matches_current_ui_controls(self):
        content = build_request_message(
            "request", "a fox", enable_pro=False, num_generations=99
        )["item"]["content"][0]
        self.assertFalse(content["properties"]["enable_pro"])
        self.assertFalse(content["properties"]["skip_upsampler"])
        self.assertEqual(content["properties"]["num_generations"], 12)

    def test_imagine_quality_payload_matches_current_ui_controls(self):
        content = build_request_message(
            "request", "a fox", enable_pro=True, num_generations=99
        )["item"]["content"][0]
        self.assertTrue(content["properties"]["enable_pro"])
        self.assertTrue(content["properties"]["skip_upsampler"])
        self.assertEqual(content["properties"]["num_generations"], 12)

    def test_image_limits_and_size_mapping(self):
        self.assertEqual(max_images_for("grok-imagine-speed"), 12)
        self.assertEqual(max_images_for("grok-imagine-quality"), 12)
        self.assertEqual(resolve_aspect_ratio("1792x1024"), "3:2")
        self.assertEqual(resolve_aspect_ratio("720x1280"), "9:16")
        self.assertEqual(resolve_aspect_ratio("invalid"), "1:1")

    def test_local_image_urls_use_the_gateway_origin(self):
        self.assertEqual(
            local_image_url("image-id", "https://api.example.test/"),
            "https://api.example.test/v1/images/image-id",
        )

    def test_video_payload_matches_current_imagine_controls(self):
        payload = build_video_request(
            prompt="cyberpunk city",
            aspect_ratio="16:9",
            resolution_name="720p",
            video_length=10,
        )
        self.assertEqual(payload["modelName"], "imagine-video-gen")
        self.assertEqual(payload["message"], "cyberpunk city --mode=custom")
        config = payload["responseMetadata"]["modelConfigOverride"]["modelMap"][
            "videoGenModelConfig"
        ]
        self.assertEqual(
            config,
            {
                "mode": "custom",
                "aspectRatio": "16:9",
                "videoLength": 10,
                "resolutionName": "720p",
            },
        )

    def test_video_models_durations_ratios_and_local_relay(self):
        self.assertEqual(resolution_for_model("grok-imagine-video-480p"), "480p")
        self.assertEqual(resolution_for_model("grok-imagine-video-720p"), "720p")
        self.assertEqual(validate_video_duration("6"), 6)
        self.assertEqual(validate_video_duration(10), 10)
        self.assertEqual(resolve_video_aspect_ratio("1280x720"), "16:9")
        self.assertEqual(resolve_video_aspect_ratio(None, "2:3"), "2:3")
        self.assertEqual(
            local_video_url("video-id", "https://api.example.test/"),
            "https://api.example.test/v1/videos/video-id/content",
        )


class GeneratedImageCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_image_is_saved_to_the_local_cache(self):
        captured: dict[str, object] = {}
        original = images_module.save_local_image

        def _save(raw: bytes, mime: str, image_id: str) -> str:
            captured.update(raw=raw, mime=mime, image_id=image_id)
            return image_id

        images_module.save_local_image = _save
        try:
            raw, mime, saved = await images_module.cache_generated_image(
                token="unused",
                url="",
                blob_b64=base64.b64encode(b"cached-image").decode(),
                image_id="generated-image-id",
            )
        finally:
            images_module.save_local_image = original

        self.assertEqual(raw, b"cached-image")
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(saved)
        self.assertEqual(captured["raw"], b"cached-image")
        self.assertEqual(captured["image_id"], "generated-image-id")


class ReferenceImageInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_reference_limits_and_data_uri_normalization(self):
        self.assertEqual(MAX_IMAGE_REFERENCES, 5)
        self.assertEqual(MAX_VIDEO_REFERENCES, 7)
        data_uri = "data:image/png;base64," + base64.b64encode(b"png-data").decode()
        items = await normalize_reference_images(
            [data_uri] * MAX_IMAGE_REFERENCES,
            max_count=MAX_IMAGE_REFERENCES,
        )
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0]["mime"], "image/png")
        self.assertEqual(base64.b64decode(items[0]["data"]), b"png-data")

    async def test_reference_count_above_current_limits_is_rejected(self):
        data_uri = "data:image/png;base64," + base64.b64encode(b"x").decode()
        with self.assertRaisesRegex(Exception, "at most 5"):
            await normalize_reference_images(
                [data_uri] * 6,
                max_count=MAX_IMAGE_REFERENCES,
            )
        with self.assertRaisesRegex(Exception, "at most 7"):
            await normalize_reference_images(
                [data_uri] * 8,
                max_count=MAX_VIDEO_REFERENCES,
            )


if __name__ == "__main__":
    unittest.main()
