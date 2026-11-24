"""DeepSeek vision-token grid: fixtures ported from DSH ``image-tokens.spec.ts``."""

from __future__ import annotations

import asyncio
import base64
import struct
from typing import Any

import pytest

from atlas.models.image_tokens import (
    CELL_SIZE,
    DOWNSAMPLE_RATIO,
    MAX_IMAGE_TOKENS,
    MAX_SOURCE_DIMENSION,
    MIN_PIXELS,
    PATCH_SIZE,
    deepseek_image_tokens,
    deepseek_image_tokens_from_url,
    deepseek_message_image_tokens,
    deepseek_request_image_dimensions,
    grid_cells,
    grid_tokens,
    image_dimensions_from_data_url,
)

pytestmark = pytest.mark.unit


def _data_url(media_type: str, payload: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"


def _png_bytes(width: int, height: int) -> bytes:
    ihdr = struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _gif_bytes(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00"


def _bmp_bytes(width: int, height: int) -> bytes:
    return b"BM" + b"\x00" * 16 + struct.pack("<ii", width, height)


def _jpeg_bytes(width: int, height: int) -> bytes:
    sof = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + b"\x08"
        + struct.pack(">HH", height, width)
        + b"\x03"
        + b"\x01\x11\x00" * 3
    )
    return b"\xff\xd8" + sof + b"\xff\xd9"


def _webp_bytes(width: int, height: int) -> bytes:
    payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        (100, 100, 184),
        (544, 544, 184),
        (640, 480, 206),
        (800, 800, 422),
        (1024, 768, 496),
        (1066, 600, 407),
        (1300, 1300, 994),
        (1920, 1080, 968),
        (2000, 2000, 994),
        (5000, 5000, 994),
        (300, 50, 200),
        (8192, 100, 593),
        (16, 8192, 590),
    ],
)
def test_prices_published_v41_grid(width: int, height: int, expected: int) -> None:
    assert deepseek_image_tokens(width, height) == expected


def test_configuration_constants_match_dsh_v41() -> None:
    assert PATCH_SIZE == 14
    assert DOWNSAMPLE_RATIO == 3
    assert MAX_IMAGE_TOKENS == 1024
    assert MIN_PIXELS == 544 * 544
    assert CELL_SIZE == 42


def test_grid_helpers_match_the_published_formulae() -> None:
    assert grid_tokens(13, 13) == 184
    assert grid_cells(546) == 13
    assert grid_cells(42) == 1
    assert grid_cells(56) == 2


@pytest.mark.parametrize(
    ("width", "height"),
    [(2000, 2000), (5000, 5000), (8192, 8192), (16, 8192), (9000, 1), (1, 9000)],
)
def test_caps_every_image_at_1024_tokens(width: int, height: int) -> None:
    assert deepseek_image_tokens(width, height) <= 1024


def test_prices_small_images_at_the_documented_scale_up_floor() -> None:
    assert deepseek_image_tokens(100, 100) == deepseek_image_tokens(544, 544)


def test_solves_a_one_row_grid_for_an_extremely_wide_image() -> None:
    assert deepseek_image_tokens(9000, 1) == 1024


def test_solves_a_one_column_grid_for_an_extremely_tall_image() -> None:
    assert deepseek_image_tokens(1, 9000) == 1024


def test_converges_through_repeated_projection_passes() -> None:
    assert deepseek_image_tokens(12, 1123) == 380
    assert deepseek_image_tokens(89, 2076) == 254


def test_request_dimensions_can_cross_a_token_cell_boundary() -> None:
    sent = deepseek_request_image_dimensions(1224, 1429)
    assert tuple(sent) == (1187, 1386)
    assert deepseek_image_tokens(1224, 1429) == 959
    assert deepseek_image_tokens(sent.width, sent.height) == 992


@pytest.mark.parametrize(
    ("width", "height", "expected_width", "expected_height"),
    [
        (800, 800, 800, 800),
        (1302, 1302, 1302, 1302),
        (8192, 78, 8192, 78),
        (1, 9000, 1, 9000),
    ],
)
def test_sends_fitting_images_unchanged(
    width: int, height: int, expected_width: int, expected_height: int
) -> None:
    assert tuple(deepseek_request_image_dimensions(width, height)) == (
        expected_width,
        expected_height,
    )


@pytest.mark.parametrize(
    ("width", "height", "expected_width", "expected_height"),
    [
        (1303, 1303, 1302, 1302),
        (2048, 2048, 1302, 1302),
        (2048, 1024, 1848, 924),
        (3840, 2160, 1708, 961),
        (1080, 2400, 838, 1862),
    ],
)
def test_downscales_to_the_solved_long_edge(
    width: int, height: int, expected_width: int, expected_height: int
) -> None:
    sent = deepseek_request_image_dimensions(width, height)
    assert tuple(sent) == (expected_width, expected_height)
    assert deepseek_image_tokens(sent.width, sent.height) == deepseek_image_tokens(width, height)


@pytest.mark.parametrize("bad", [0, -1, -2048])
@pytest.mark.parametrize(
    "function", [deepseek_image_tokens, deepseek_request_image_dimensions]
)
def test_rejects_non_positive_dimensions(function: Any, bad: int) -> None:
    with pytest.raises(ValueError):
        function(bad, 100)
    with pytest.raises(ValueError):
        function(100, bad)


@pytest.mark.parametrize("bad", [1.5, 100.0, "100", None, True])
@pytest.mark.parametrize(
    "function", [deepseek_image_tokens, deepseek_request_image_dimensions]
)
def test_rejects_non_integer_dimensions(function: Any, bad: Any) -> None:
    with pytest.raises(ValueError):
        function(bad, 100)
    with pytest.raises(ValueError):
        function(100, bad)


@pytest.mark.parametrize(
    "function", [deepseek_image_tokens, deepseek_request_image_dimensions]
)
def test_rejects_oversized_dimensions(function: Any) -> None:
    with pytest.raises(ValueError):
        function(MAX_SOURCE_DIMENSION + 1, 100)
    with pytest.raises(ValueError):
        function(100, 2**31)
    with pytest.raises(ValueError):
        function(10**9, 10**9)


@pytest.mark.parametrize(
    ("payload", "width", "height"),
    [
        (_png_bytes(800, 800), 800, 800),
        (_gif_bytes(300, 50), 300, 50),
        (_bmp_bytes(100, 100), 100, 100),
        (_jpeg_bytes(640, 480), 640, 480),
        (_webp_bytes(1024, 768), 1024, 768),
    ],
)
def test_reads_intrinsic_dimensions_without_image_libraries(
    payload: bytes, width: int, height: int
) -> None:
    assert tuple(image_dimensions_from_data_url(_data_url("image/x-test", payload))) == (
        width,
        height,
    )


def test_unknown_or_remote_image_urls_have_no_grid_price() -> None:
    assert image_dimensions_from_data_url("https://example.com/a.png") is None
    assert image_dimensions_from_data_url("data:image/png;base64,not-base64") is None
    assert deepseek_image_tokens_from_url("https://example.com/a.png") is None


def test_prices_base64_images_in_request_messages() -> None:
    messages = [
        {"role": "system", "content": "be brief"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {
                    "type": "image_url",
                    "image_url": {"url": _data_url("image/png", _png_bytes(800, 800))},
                },
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": base64.b64encode(_jpeg_bytes(640, 480)).decode("ascii"),
                    },
                },
            ],
        },
    ]
    assert deepseek_message_image_tokens(messages) == 422 + 206


def test_prices_multimodal_envelopes_and_explicit_dimensions() -> None:
    messages = [
        {
            "role": "tool",
            "content": {
                "_multimodal": True,
                "content": [
                    {"type": "text", "text": "shot"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/shot.png"}},
                ],
            },
        },
        {
            "role": "user",
            "content": [
                {"type": "input_image", "image_url": {"url": "x"}, "width": 544, "height": 544},
            ],
        },
    ]
    assert deepseek_message_image_tokens(messages) == MAX_IMAGE_TOKENS + 184


def test_text_only_messages_have_no_image_tokens() -> None:
    assert deepseek_message_image_tokens([{"role": "user", "content": "hello"}]) == 0
    assert deepseek_message_image_tokens(None) == 0


class _RecordingBudget:
    """Abort the request at reserve() while recording the estimate."""

    cost_limit_usd = None

    def __init__(self) -> None:
        self.estimates: list[int] = []

    def reserve(self, request_id: str, estimated_input_tokens: int, **kwargs: Any) -> bool:
        self.estimates.append(estimated_input_tokens)
        return False

    def release(self, request_id: str) -> None:
        return None

    def record(self, tokens: int) -> None:
        return None


def _router_estimate(monkeypatch: pytest.MonkeyPatch, provider: str, wire_model: str,
                     messages: list[dict[str, Any]]) -> int:
    import atlas.models.tokens as tokens_module
    import atlas.usage as usage_module
    from atlas.models.router import ModelRouter, RouteSpec

    budget = _RecordingBudget()
    monkeypatch.setattr(tokens_module, "estimate_tokens", lambda value, **kwargs: 7)
    monkeypatch.setattr(usage_module, "env_run_usage_budget", lambda: budget)
    route = RouteSpec(
        provider=provider,
        api_mode="openai",
        model=f"{provider}/model",
        base_url="https://example.invalid",
        wire_model=wire_model,
    )
    router = ModelRouter(object())
    with pytest.raises(RuntimeError, match="not sent"):
        asyncio.run(router.complete(route, messages))
    assert len(budget.estimates) == 1
    return budget.estimates[0]


def test_router_budget_estimate_counts_deepseek_images(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {
                    "type": "image_url",
                    "image_url": {"url": _data_url("image/png", _png_bytes(800, 800))},
                },
            ],
        }
    ]
    assert _router_estimate(monkeypatch, "deepseek", "deepseek-chat", messages) == 7 + 422
    assert _router_estimate(monkeypatch, "d1api", "deepseek-v4.1-flash", messages) == 7 + 422


def test_router_budget_estimate_leaves_other_routes_and_text_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_message = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {
                    "type": "image_url",
                    "image_url": {"url": _data_url("image/png", _png_bytes(800, 800))},
                },
            ],
        }
    ]
    assert _router_estimate(monkeypatch, "openai", "gpt-4o", image_message) == 7
    assert _router_estimate(
        monkeypatch, "deepseek", "deepseek-chat", [{"role": "user", "content": "plain"}]
    ) == 7


def test_router_reserves_the_real_run_budget_with_image_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.models.router as router_module
    import atlas.models.tokens as tokens_module
    from atlas.models.router import ModelRouter, RouteSpec
    from atlas.usage import RunUsageBudget, use_run_usage_budget

    budget = RunUsageBudget(limit=100_000)
    reserved_in_flight: list[int] = []

    def fake_post(
        route: Any, messages: Any, kwargs: Any, network: Any, semaphore: Any,
        allow_transport_retries: bool = True,
    ) -> dict:
        reserved_in_flight.append(budget.reserved)
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 7 + 422, "completion_tokens": 1},
        }

    monkeypatch.setattr(router_module, "_post_completion_queued", fake_post)
    monkeypatch.setattr(tokens_module, "estimate_tokens", lambda value, **kwargs: 7)
    route = RouteSpec(
        provider="deepseek",
        api_mode="openai",
        model="deepseek/deepseek-chat",
        base_url="https://example.invalid",
        wire_model="deepseek-chat",
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {
                    "type": "image_url",
                    "image_url": {"url": _data_url("image/png", _png_bytes(800, 800))},
                },
            ],
        }
    ]
    with use_run_usage_budget(budget):
        result = asyncio.run(ModelRouter(object()).complete(route, messages))
    assert result.text == "ok"
    assert reserved_in_flight == [7 + 422]
    assert budget.reserved == 0
    assert budget.used == 7 + 422
