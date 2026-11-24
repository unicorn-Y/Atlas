"""DeepSeek vision-token accounting: the provider's published image-token

calculator (api-docs.deepseek.com, Token & Token Usage) ported in its current
``v41`` configuration. The provider scales an image below 544x544 total pixels
up, aligns it to a 14px-patch grid, downsamples 3:1 per axis into token cells,
and caps one image at 1024 tokens by solving the largest aspect-preserving grid
inside that budget. The count is exact: this configuration has no alignment
pad and no aspect-ratio clamp. Actual provider usage remains authoritative.

Source of truth: deepseek-harness ``packages/llm/llm-deepseek/src/image-tokens.ts``
at v41, including ``longEdgeDimensions`` from
``packages/attachment/attachment/src/request-projection.ts``.
"""

from __future__ import annotations

import base64
import binascii
import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

#: Vision patch edge in pixels.
PATCH_SIZE = 14
#: Per-axis patch-to-token downsampling ratio.
DOWNSAMPLE_RATIO = 3
#: Provider cap on tokens for one request image.
MAX_IMAGE_TOKENS = 1024
#: Total-pixel floor; smaller images are scaled up before grid projection.
MIN_PIXELS = 544 * 544
#: Pixels covered by one token cell along either axis.
CELL_SIZE = PATCH_SIZE * DOWNSAMPLE_RATIO
#: Atlas guard for dimensions the provider battery could never carry. DSH
#: itself only sees admitted attachments; the public Atlas entry points must
#: reject absurd integers before float geometry turns them into noise.
MAX_SOURCE_DIMENSION = 100_000

_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_IMAGE_PART_TYPES = frozenset({"image", "image_url", "input_image"})
_DATA_URL_SNIFF_BYTES = 64 * 1024


class ImageDimensions(NamedTuple):
    """Integer width and height of one request image."""

    width: int
    height: int


@dataclass(frozen=True)
class GridResize:
    """One scale-pad-project result for a single image."""

    grid_height: int
    grid_width: int
    best_height: int
    best_width: int
    num_tokens: int


def _int_div(value: int, divisor: int) -> int:
    return math.floor(value / divisor)


def _ceil_div(value: int, divisor: int) -> int:
    return math.floor((value + divisor - 1) / divisor)


def _js_round(value: float) -> int:
    """``Math.round`` semantics: nearest integer, ties toward +infinity."""
    return math.floor(value + 0.5)


def _source_dimension(value: Any, name: str) -> int:
    """Validate one source-image dimension for the public entry points."""
    if type(value) is not int:
        raise ValueError(f"image {name} must be a positive integer")
    if value <= 0:
        raise ValueError(f"image {name} must be a positive integer")
    if value > MAX_SOURCE_DIMENSION:
        raise ValueError(
            f"image {name} {value} exceeds the supported {MAX_SOURCE_DIMENSION}px limit"
        )
    return value


def _positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def grid_tokens(grid_height: int, grid_width: int) -> int:
    """Token count of one grid: every row carries a separator, plus two framing tokens."""
    grid_height = _positive_int(grid_height, "grid_height")
    grid_width = _positive_int(grid_width, "grid_width")
    return grid_height * (grid_width + 1) + 2


def grid_cells(padded_length: int) -> int:
    """Token-cell count along one padded pixel axis."""
    padded_length = _positive_int(padded_length, "padded_length")
    return _ceil_div(_int_div(padded_length, PATCH_SIZE), DOWNSAMPLE_RATIO)


def solve_resize_ratio(height: int, width: int, budget: int) -> GridResize:
    """Solve the largest grid within ``budget`` tokens preserving the aspect ratio."""
    height = _positive_int(height, "height")
    width = _positive_int(width, "width")
    budget = _positive_int(budget, "budget")
    if budget < 3:
        raise ValueError("budget must be at least 3 tokens")
    aspect = height / width
    ideal_grid_width = math.sqrt((budget - 2) / aspect + 0.25) - 0.5
    ideal_grid_height = ideal_grid_width * aspect
    if ideal_grid_width < 1:
        solved_grid_width = 1
        solved_grid_height = _int_div(budget - 2, solved_grid_width + 1)
        best_width = solved_grid_width * CELL_SIZE
        best_height = solved_grid_height * CELL_SIZE
    elif ideal_grid_height < 1:
        solved_grid_height = 1
        solved_grid_width = _int_div(budget - 2, solved_grid_height) - 1
        best_width = solved_grid_width * CELL_SIZE
        best_height = solved_grid_height * CELL_SIZE
    else:
        solved_grid_width = math.trunc(ideal_grid_width)
        solved_grid_height = math.trunc(ideal_grid_height)
        scale = min(
            solved_grid_width * CELL_SIZE / width,
            solved_grid_height * CELL_SIZE / height,
        )
        best_width = math.trunc(width * scale / PATCH_SIZE) * PATCH_SIZE
        best_height = math.trunc(height * scale / PATCH_SIZE) * PATCH_SIZE
    grid_height = grid_cells(best_height)
    grid_width = grid_cells(best_width)
    return GridResize(
        grid_height=grid_height,
        grid_width=grid_width,
        best_height=best_height,
        best_width=best_width,
        num_tokens=grid_tokens(grid_height, grid_width),
    )


def safe_resize(height: int, width: int, padded_height: int, padded_width: int) -> GridResize:
    """Project padded pixel dimensions onto the largest in-budget token grid."""
    height = _positive_int(height, "height")
    width = _positive_int(width, "width")
    padded_height = _positive_int(padded_height, "padded_height")
    padded_width = _positive_int(padded_width, "padded_width")
    grid_height = grid_cells(padded_height)
    grid_width = grid_cells(padded_width)
    direct = GridResize(
        grid_height=grid_height,
        grid_width=grid_width,
        best_height=padded_height,
        best_width=padded_width,
        num_tokens=grid_tokens(grid_height, grid_width),
    )
    if direct.num_tokens <= MAX_IMAGE_TOKENS:
        return direct
    solved = solve_resize_ratio(height, width, MAX_IMAGE_TOKENS)
    if solved.num_tokens > MAX_IMAGE_TOKENS:
        raise ValueError(
            f"deepseek image tokens: no grid fits the token budget for {width}x{height}"
        )
    return solved


def resize_once(width: int, height: int) -> GridResize:
    """One scale-pad-project pass; the caller iterates it to a fixpoint."""
    width = _positive_int(width, "width")
    height = _positive_int(height, "height")
    scaled_width = width
    scaled_height = height
    pixels = scaled_width * scaled_height
    if pixels < MIN_PIXELS and pixels > 0:
        scale = math.sqrt(MIN_PIXELS / pixels)
        scaled_width = math.trunc(scaled_width * scale)
        scaled_height = math.trunc(scaled_height * scale)
    padded_width = _ceil_div(scaled_width, PATCH_SIZE) * PATCH_SIZE
    padded_height = _ceil_div(scaled_height, PATCH_SIZE) * PATCH_SIZE
    return safe_resize(scaled_height, scaled_width, padded_height, padded_width)


def _same_resize(left: GridResize, right: GridResize) -> bool:
    return left == right


def _long_edge_dimensions(width: int, height: int, long_edge: int) -> ImageDimensions:
    """Aspect-preserving dimensions with an exact long edge (DSH attachment port)."""
    if long_edge >= max(width, height):
        return ImageDimensions(width, height)
    if width >= height:
        return ImageDimensions(long_edge, max(1, _js_round(long_edge * height / width)))
    return ImageDimensions(max(1, _js_round(long_edge * width / height)), long_edge)


def deepseek_request_image_dimensions(width: int, height: int) -> ImageDimensions:
    """Dimensions the harness sends so the provider keeps the whole image.

    The source itself when its patch-padded grid fits the token cap, otherwise
    the source aspect ratio at the solved grid's long edge. The provider pads
    the short edge to whole patches on its side. Small images are never
    enlarged.
    """
    width = _source_dimension(width, "width")
    height = _source_dimension(height, "height")
    padded_width = _ceil_div(width, PATCH_SIZE) * PATCH_SIZE
    padded_height = _ceil_div(height, PATCH_SIZE) * PATCH_SIZE
    if grid_tokens(grid_cells(padded_height), grid_cells(padded_width)) <= MAX_IMAGE_TOKENS:
        return ImageDimensions(width, height)
    solved = solve_resize_ratio(height, width, MAX_IMAGE_TOKENS)
    return _long_edge_dimensions(
        width, height, solved.best_width if width >= height else solved.best_height
    )


def deepseek_image_tokens(width: int, height: int) -> int:
    """Vision tokens DeepSeek charges for one request image of the given dimensions."""
    width = _source_dimension(width, "width")
    height = _source_dimension(height, "height")
    result = resize_once(width, height)
    for _iteration in range(1, 10):
        following = resize_once(result.best_width, result.best_height)
        if _same_resize(following, result):
            return result.num_tokens
        result = following
    raise ValueError(
        f"deepseek image tokens: resize did not converge for {width}x{height}"
    )


def _decode_data_url_prefix(data_url: str) -> bytes | None:
    """Decode a bounded prefix of a base64 image data URL (no full-payload decode)."""
    header, separator, payload = data_url.partition(",")
    if not separator or ";base64" not in header.lower():
        return None
    if not header.lower().startswith("data:image/"):
        return None
    compact = "".join(
        payload[: (_DATA_URL_SNIFF_BYTES * 4 // 3) + 4].split()
    )
    # Read only the first 64 KiB of image bytes; format headers live well inside.
    prefix = compact[: (_DATA_URL_SNIFF_BYTES * 4 // 3) + 4]
    prefix = prefix[: len(prefix) - len(prefix) % 4]
    try:
        return base64.b64decode(prefix, validate=False)
    except (binascii.Error, ValueError):
        return None


def _png_dimensions(raw: bytes) -> ImageDimensions | None:
    if len(raw) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n") or raw[12:16] != b"IHDR":
        return None
    width = int.from_bytes(raw[16:20], "big")
    height = int.from_bytes(raw[20:24], "big")
    return ImageDimensions(width, height) if width > 0 and height > 0 else None


def _gif_dimensions(raw: bytes) -> ImageDimensions | None:
    if len(raw) < 10 or raw[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    width = int.from_bytes(raw[6:8], "little")
    height = int.from_bytes(raw[8:10], "little")
    return ImageDimensions(width, height) if width > 0 and height > 0 else None


def _bmp_dimensions(raw: bytes) -> ImageDimensions | None:
    if len(raw) < 26 or raw[:2] != b"BM":
        return None
    width = int.from_bytes(raw[18:22], "little", signed=True)
    height = int.from_bytes(raw[22:26], "little", signed=True)
    if width <= 0 or height == 0:
        return None
    return ImageDimensions(width, abs(height))


def _jpeg_dimensions(raw: bytes) -> ImageDimensions | None:
    if len(raw) < 4 or raw[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 4 <= len(raw):
        if raw[index] != 0xFF:
            index += 1
            continue
        marker = raw[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment_length = int.from_bytes(raw[index + 2:index + 4], "big")
        if segment_length < 2:
            return None
        if marker in _JPEG_SOF_MARKERS and index + 9 <= len(raw):
            height = int.from_bytes(raw[index + 5:index + 7], "big")
            width = int.from_bytes(raw[index + 7:index + 9], "big")
            return ImageDimensions(width, height) if width > 0 and height > 0 else None
        index += 2 + segment_length
    return None


def _webp_dimensions(raw: bytes) -> ImageDimensions | None:
    if len(raw) < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        return None
    chunk = raw[12:16]
    if chunk == b"VP8X":
        if len(raw) < 30:
            return None
        width = 1 + int.from_bytes(raw[24:27], "little")
        height = 1 + int.from_bytes(raw[27:30], "little")
        return ImageDimensions(width, height)
    if chunk == b"VP8 ":
        if len(raw) < 30 or raw[23:26] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(raw[26:28], "little") & 0x3FFF
        height = int.from_bytes(raw[28:30], "little") & 0x3FFF
        return ImageDimensions(width, height) if width > 0 and height > 0 else None
    if chunk == b"VP8L":
        if len(raw) < 25 or raw[20] != 0x2F:
            return None
        bits = int.from_bytes(raw[21:25], "little")
        return ImageDimensions((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    return None


def image_dimensions_from_bytes(
    raw: bytes | bytearray | memoryview | None,
) -> ImageDimensions | None:
    """Best-effort intrinsic dimensions from encoded image bytes.

    Supports PNG, GIF, BMP, JPEG and WebP without third-party image libraries.
    Returns ``None`` when the format or header is not recognised.
    """
    if not raw:
        return None
    data = bytes(raw)
    parsers = (
        _png_dimensions,
        _gif_dimensions,
        _bmp_dimensions,
        _jpeg_dimensions,
        _webp_dimensions,
    )
    for parser in parsers:
        dimensions = parser(data)
        if dimensions is not None:
            return dimensions
    return None


def image_dimensions_from_data_url(data_url: Any) -> ImageDimensions | None:
    """Intrinsic dimensions from a base64 ``data:image/...`` URL, if the header is supported."""
    if not isinstance(data_url, str):
        return None
    raw = _decode_data_url_prefix(data_url)
    return image_dimensions_from_bytes(raw)


def deepseek_image_tokens_from_url(data_url: Any) -> int | None:
    """Grid token price for one base64 image data URL, or ``None`` when unreadable."""
    dimensions = image_dimensions_from_data_url(data_url)
    if dimensions is None:
        return None
    try:
        return deepseek_image_tokens(dimensions.width, dimensions.height)
    except ValueError:
        return None


def is_deepseek_route(route: Any) -> bool:
    """Whether the published DeepSeek vision-token grid prices this route.

    Accepts the runtime ``RouteSpec`` as well as the plain mapping the kernel
    hands to surface metering. A relay exposing a ``deepseek-`` model id is
    priced like the provider itself; other routes keep their own heuristic.
    """
    if isinstance(route, Mapping):
        provider = str(route.get("provider") or route.get("provider_name") or "").lower()
        model = str(
            route.get("wire_model") or route.get("model") or route.get("id") or ""
        ).lower()
    else:
        provider = str(getattr(route, "provider", "") or "").lower()
        model = str(getattr(route, "wire_model", "") or getattr(route, "model", "") or "").lower()
    if provider.startswith("deepseek"):
        return True
    return model.startswith("deepseek-") or model.startswith("deepseek/")


def iter_image_parts(
    messages: Sequence[Mapping[str, Any]] | None,
) -> Iterator[Mapping[str, Any]]:
    """Yield every image occurrence in request messages, in positional order."""
    yield from _iter_image_parts(messages)


def _iter_image_parts(messages: Sequence[Mapping[str, Any]] | None) -> Iterator[Mapping[str, Any]]:
    for message in messages or ():
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if isinstance(content, Mapping):
            if content.get("type") in _IMAGE_PART_TYPES:
                yield content
                continue
            nested = content.get("_multimodal")
            if nested:
                blocks = content.get("content")
                if isinstance(blocks, Sequence) and not isinstance(blocks, (str, bytes)):
                    for block in blocks:
                        if isinstance(block, Mapping) and block.get("type") in _IMAGE_PART_TYPES:
                            yield block
            continue
        if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") in _IMAGE_PART_TYPES:
                    yield block


def _part_dimensions(part: Mapping[str, Any]) -> ImageDimensions | None:
    width = part.get("width")
    height = part.get("height")
    if type(width) is int and type(height) is int and width > 0 and height > 0:
        return ImageDimensions(width, height)
    image_url = part.get("image_url")
    if isinstance(image_url, Mapping):
        width = image_url.get("width")
        height = image_url.get("height")
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            return ImageDimensions(width, height)
    source = part.get("source")
    if isinstance(source, Mapping):
        width = source.get("width")
        height = source.get("height")
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            return ImageDimensions(width, height)
    return None


def _part_url(part: Mapping[str, Any]) -> str | None:
    image_url = part.get("image_url")
    if isinstance(image_url, str):
        return image_url
    if isinstance(image_url, Mapping):
        url = image_url.get("url")
        if isinstance(url, str):
            return url
    url = part.get("url")
    if isinstance(url, str):
        return url
    source = part.get("source")
    if isinstance(source, Mapping) and source.get("type") == "url":
        url = source.get("url")
        if isinstance(url, str):
            return url
    return None


def _part_base64(part: Mapping[str, Any]) -> tuple[str, str] | None:
    source = part.get("source")
    if not isinstance(source, Mapping) or source.get("type") != "base64":
        return None
    data = source.get("data")
    if not isinstance(data, str):
        return None
    media_type = source.get("media_type")
    if not isinstance(media_type, str) or not media_type.startswith("image/"):
        media_type = "image/png"
    return media_type, data


def image_dimensions_from_part(part: Mapping[str, Any]) -> ImageDimensions | None:
    """Best-effort dimensions for one image content part.

    Prefers explicit ``width``/``height`` metadata (top level, ``image_url`` or
    ``source``), then decodes the header of an inline base64 payload. Remote
    URLs remain unknown: metering never fetches an image.
    """
    dimensions = _part_dimensions(part)
    if dimensions is not None:
        return dimensions
    base64_part = _part_base64(part)
    if base64_part is not None:
        media_type, data = base64_part
        return image_dimensions_from_data_url(f"data:{media_type};base64,{data}")
    url = _part_url(part)
    if url is not None:
        return image_dimensions_from_data_url(url)
    return None


def deepseek_image_tokens_for_part(part: Mapping[str, Any]) -> int:
    """Grid price for one image part; the provider cap when it cannot be read."""
    dimensions = image_dimensions_from_part(part)
    if dimensions is not None:
        try:
            return deepseek_image_tokens(dimensions.width, dimensions.height)
        except ValueError:
            return MAX_IMAGE_TOKENS
    return MAX_IMAGE_TOKENS


def strip_image_payloads(
    messages: Sequence[Mapping[str, Any]] | None, *, placeholder: str = "",
) -> list[dict[str, Any]]:
    """Copy request messages with every image payload replaced by placeholder text.

    Used for text-side token estimation: an inline image is a base64 blob, not
    prose, and must never be charged to the text estimator as well as to the
    image grid. Messages without images are returned unchanged (same objects),
    so text-only estimation keeps its existing inputs exactly.
    """
    projected: list[dict[str, Any]] = []
    for message in messages or ():
        if not isinstance(message, Mapping):
            projected.append(message)  # type: ignore[arg-type]
            continue
        content = message.get("content")
        if isinstance(content, list):
            projected.append({
                **message,
                "content": [
                    {"type": "text", "text": placeholder}
                    if isinstance(part, Mapping) and part.get("type") in _IMAGE_PART_TYPES
                    else part
                    for part in content
                ],
            })
            continue
        if isinstance(content, Mapping) and content.get("_multimodal"):
            summary = content.get("text_summary")
            projected.append({
                **message,
                "content": summary if isinstance(summary, str) else placeholder,
            })
            continue
        projected.append(dict(message))
    return projected


def _price_image_part(part: Mapping[str, Any]) -> int:
    return deepseek_image_tokens_for_part(part)


def deepseek_message_image_tokens(messages: Sequence[Mapping[str, Any]] | None) -> int:
    """Sum the DeepSeek grid price of every image occurrence in request messages.

    Reads OpenAI-style ``image_url`` blocks, Anthropic-style ``image``/``source``
    blocks and Atlas ``_multimodal`` envelopes. A base64 payload is priced from
    its intrinsic header dimensions; remote URLs and unrecognised headers use
    the provider cap as a conservative upper bound.
    """
    return sum(_price_image_part(part) for part in _iter_image_parts(messages))
