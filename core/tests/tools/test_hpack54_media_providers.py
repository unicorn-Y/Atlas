"""HPACK-54 media provider capability matrix, pruning and token billing probes."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image

pytestmark = pytest.mark.unit


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), (200, 40, 90)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_capability_matrix_describes_every_registered_provider():
    from atlas.tools.media_providers import (
        CAPABILITY_FLAGS,
        capability_matrix,
        registry,
    )

    matrix = capability_matrix()
    assert "atlas_model_gateway" in matrix["image"]
    assert "xai" in matrix["video"]
    assert "fal" in matrix["video"]
    for family in ("image", "video"):
        for provider_id, flags in matrix[family].items():
            assert set(flags) == set(CAPABILITY_FLAGS), provider_id
            assert flags["supports_seed"] == registry.get(provider_id).supports("supports_seed")

    assert matrix["video"]["xai"]["supports_negative_prompt"] is False
    assert matrix["video"]["xai"]["supports_seed"] is False
    assert matrix["video"]["fal"]["supports_negative_prompt"] is True
    assert matrix["video"]["fal"]["supports_audio"] is True
    assert matrix["image"]["atlas_model_gateway"]["supports_edit"] is True
    assert matrix["image"]["deepinfra"]["supports_edit"] is False


def test_prune_params_drops_unsupported_capabilities():
    from atlas.tools.media_providers import get_provider, prune_params

    xai = get_provider("xai")
    result = prune_params(xai, {
        "model": "grok-imagine-video-1.5",
        "prompt": "a kite",
        "duration": 8,
        "resolution": "720p",
        "image_url": "https://example.com/start.png",
        "negative_prompt": "blurry",
        "seed": 42,
        "aspect_ratio": "16:9",
        "generate_audio": True,
    })
    assert set(result.params) == {
        "model", "prompt", "duration", "resolution", "image_url",
    }
    assert set(result.dropped) == {
        "negative_prompt", "seed", "aspect_ratio", "generate_audio",
    }
    assert result.overrides == ()

    deepinfra = get_provider("deepinfra")
    image_result = prune_params(deepinfra, {
        "prompt": "a fox",
        "image_url": "https://example.com/source.png",
        "negative_prompt": "blurry",
        "seed": 7,
    })
    assert set(image_result.params) == {"prompt", "seed"}
    assert set(image_result.dropped) == {"image_url", "negative_prompt"}


def test_explicit_override_is_never_degraded():
    from atlas.tools.media_providers import get_provider, prune_params

    xai = get_provider("xai")
    everything = {
        "prompt": "a kite",
        "negative_prompt": "blurry",
        "seed": 42,
        "_explicit_override": True,
    }
    result = prune_params(xai, everything)
    assert result.explicit is True
    assert result.dropped == ()
    assert result.params["negative_prompt"] == "blurry"
    assert result.params["seed"] == 42
    assert set(result.overrides) == {"negative_prompt", "seed"}
    assert "_explicit_override" not in result.params

    selected = prune_params(xai, {
        "prompt": "a kite",
        "negative_prompt": "blurry",
        "seed": 9,
        "_explicit_override": ["negative_prompt"],
    })
    assert "negative_prompt" in selected.params
    assert selected.params["negative_prompt"] == "blurry"
    assert "seed" not in selected.params
    assert selected.dropped == ("seed",)

    legacy = prune_params(xai, {
        "prompt": "a kite",
        "seed": 5,
        "explicit": True,
    })
    assert legacy.explicit is True
    assert legacy.params["seed"] == 5


def test_usage_meter_hook_is_duck_typed_and_non_blocking():
    from atlas.tools.media_providers import get_provider, record_provider_usage

    class Meter:
        def __init__(self):
            self.records = []

        def record_usage(self, payload):
            self.records.append(payload)

    class Broken:
        def record_usage(self, payload):
            raise RuntimeError("meter offline")

    gateway = get_provider("atlas_model_gateway")
    meter = Meter()
    assert record_provider_usage(
        meter, provider=gateway, operation="image_generate", model="m",
        usage={"input_tokens": 10, "output_tokens": 20}) is True
    assert meter.records[0]["provider"] == "atlas_model_gateway"
    assert meter.records[0]["billing"] == "token"
    assert meter.records[0]["usage"]["output_tokens"] == 20

    # Request-billed providers are not token-metered.
    assert record_provider_usage(
        meter, provider=get_provider("xai"), operation="video_generation", model="m",
        usage={"input_tokens": 1}) is False
    assert len(meter.records) == 1

    assert record_provider_usage(
        Broken(), provider=gateway, operation="x", model="m",
        usage={"input_tokens": 1}) is False


def test_provider_resolution_by_explicit_and_model_prefix():
    from atlas.tools.media_providers import resolve_provider

    assert resolve_provider("image").provider_id == "atlas_model_gateway"
    assert resolve_provider("video").provider_id == "xai"
    assert resolve_provider("image", model="openrouter/flux-pro").provider_id == "openrouter"
    assert resolve_provider("image", model="deepinfra/sdxl").provider_id == "deepinfra"
    assert resolve_provider("video", model="fal-ai/pixverse/v6/text-to-video").provider_id == "fal"
    assert resolve_provider("video", model="grok-imagine-video").provider_id == "xai"
    assert resolve_provider("video", explicit="fal").provider_id == "fal"


def test_image_generate_prunes_matrix_params_and_meters_tokens():
    from atlas.tools.media_generation_search import image_generate
    from atlas.tools.media_providers import get_provider

    image_b64 = base64.b64encode(_png_bytes()).decode("ascii")

    class Handler(BaseHTTPRequestHandler):
        captured: list[dict] = []

        def do_POST(self):  # noqa: N802 - stdlib handler API
            length = int(self.headers.get("content-length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            type(self).captured.append({"path": self.path, "payload": payload})
            body = json.dumps({
                "data": [{"b64_json": image_b64}],
                "usage": {"input_tokens": 11, "output_tokens": 22},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class Meter:
        def __init__(self):
            self.records = []

        def record_usage(self, payload):
            self.records.append(payload)

    class ModelManager:
        gateway_base_url = f"http://127.0.0.1:{server.server_address[1]}"
        gateway_api_key = "test-key"

        def __init__(self):
            self.usage_meter = Meter()

        def resolve_api_key(self, provider):
            return ""

    model_mgr = ModelManager()
    try:
        result = asyncio.run(image_generate({
            "prompt": "a lighthouse at dusk",
            "model": "gpt-image-2.5-sunburst",
            "size": "1024x1024",
            "n": 1,
            "negative_prompt": "blurry",
            "seed": 99,
        }, model_mgr))
        explicit = asyncio.run(image_generate({
            "prompt": "a lighthouse at dusk",
            "model": "gpt-image-2.5-sunburst",
            "size": "1024x1024",
            "n": 1,
            "negative_prompt": "blurry",
            "_explicit_override": True,
        }, model_mgr))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result["is_error"] is False, result
    assert result["data"]["provider"] == "atlas_model_gateway"
    assert get_provider("atlas_model_gateway").supports("supports_negative_prompt") is False
    first_payload = Handler.captured[0]["payload"]
    assert "negative_prompt" not in first_payload
    assert "seed" not in first_payload
    assert first_payload["size"] == "1024x1024"
    assert first_payload["n"] == 1

    assert explicit["is_error"] is False, explicit
    second_payload = Handler.captured[1]["payload"]
    assert second_payload["negative_prompt"] == "blurry"

    assert len(model_mgr.usage_meter.records) == 2
    first_record = model_mgr.usage_meter.records[0]
    assert first_record["provider"] == "atlas_model_gateway"
    assert first_record["operation"] == "image_generate"
    assert first_record["usage"] == {"input_tokens": 11, "output_tokens": 22}