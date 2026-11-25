"""Copy-on-write compaction primitives for pins, micro-pruning and preflight gates."""

import asyncio
import base64
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import io
import json
from typing import Any, Callable, Sequence

from PIL import Image

from atlas.compaction.pruner import PruneConfig, PruneOutcome, prune_history
from .context_pin import is_pinned


@dataclass(frozen=True)
class CompactionFeasibility:
    should_compact: bool
    token_count: int
    watermark: int
    reason: str


def feasibility(
    token_count: int, *, soft_limit: int, hard_limit: int | None = None
) -> CompactionFeasibility:
    if soft_limit < 1 or (hard_limit is not None and hard_limit < soft_limit):
        raise ValueError("invalid compaction watermarks")
    if token_count < 0:
        raise ValueError("token_count must be non-negative")
    limit = hard_limit or soft_limit
    return CompactionFeasibility(
        token_count >= soft_limit,
        token_count,
        limit,
        "hard_limit"
        if token_count >= limit
        else "soft_limit"
        if token_count >= soft_limit
        else "below_watermark",
    )


def micro_compact(
    history: Sequence[dict[str, Any]], *, config: PruneConfig | None = None
) -> list[dict[str, Any]]:
    """Reuse Atlas's canonical tool-result pruner while preserving pinned rows verbatim."""
    return prune_history_preserving_pins(history, config).messages


def prune_history_preserving_pins(
    history: Sequence[dict[str, Any]], config: PruneConfig | None = None
) -> PruneOutcome:
    """Skip pinned messages during native prune and retain their exact source positions."""
    source = [dict(m) for m in history]
    eligible = [m for m in source if not is_pinned(m)]
    outcome = prune_history(eligible, config)
    iterator = iter(outcome.messages)
    return PruneOutcome(
        messages=[m if is_pinned(m) else next(iterator) for m in source],
        pruned=outcome.pruned,
        chars_before=outcome.chars_before,
        chars_after=outcome.chars_after,
    )


async def prepare_compaction(
    history: Sequence[dict[str, Any]],
    prepare: Callable[[list[dict[str, Any]]], Any],
    *,
    current_snapshot: Callable[[], Sequence[dict[str, Any]]] | None = None,
) -> Any:
    """Prepare a detached snapshot; discard its result if the owning transcript advanced."""
    snapshot = deepcopy([dict(m) for m in history])
    stamp = _snapshot_hash(snapshot)
    prepared = await asyncio.to_thread(prepare, snapshot)
    if current_snapshot is not None and _snapshot_hash(current_snapshot()) != stamp:
        return None
    return prepared


def _snapshot_hash(history: Sequence[dict[str, Any]]) -> str:
    encoded = json.dumps(
        history, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def shrink_historical_images(
    history: Sequence[dict[str, Any]], *, keep_recent: int = 2, max_side: int = 1568
) -> list[dict[str, Any]]:
    """Shrink older large inline data-URL images with Pillow; leave pins, URLs and recent media intact."""
    if keep_recent < 0:
        raise ValueError("keep_recent must be non-negative")
    copied = [dict(m) for m in history]
    image_rows = [i for i, m in enumerate(copied) if _has_image(m.get("content"))]
    for index in image_rows[:-keep_recent] if keep_recent else image_rows:
        if is_pinned(copied[index]):
            continue
        content, changed = _shrink(copied[index]["content"], max_side=max_side)
        if changed:
            copied[index]["content"] = content
            copied[index]["_atlas_images_shrunk"] = True
    return copied


def _has_image(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(p, dict) and (p.get("type") in {"image", "image_url"} or "image_url" in p)
        for p in content
    )


def _shrink(content: Any, *, max_side: int) -> tuple[Any, bool]:
    result = []
    changed = False
    for part in content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        source = part.get("source")
        anthropic = isinstance(source, dict) and source.get("type") == "base64"
        data_url = source.get("data") if anthropic else part.get("image_url")
        if isinstance(data_url, dict):
            data_url = data_url.get("url")
        if anthropic and isinstance(data_url, str):
            header = "data:" + str(source.get("media_type") or "image/png") + ";base64"
            data_url = header + "," + data_url
        if (
            not isinstance(data_url, str)
            or not data_url.startswith("data:image/")
            or ";base64," not in data_url
        ):
            result.append(part)
            continue
        _, encoded = data_url.split(",", 1)
        try:
            if len(encoded) > 24_000_000:
                result.append(part)
                continue
            raw = base64.b64decode(encoded, validate=False)
            with Image.open(io.BytesIO(raw)) as image:
                if image.width * image.height > 40_000_000:
                    result.append(part)
                    continue
                if max(image.size) <= max_side:
                    result.append(part)
                    continue
                image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                output = io.BytesIO()
                fmt = "JPEG" if image.format == "JPEG" else "PNG"
                image.save(output, format=fmt, optimize=True)
                mime = "image/jpeg" if fmt == "JPEG" else "image/png"
                encoded_image = base64.b64encode(output.getvalue()).decode()
                if anthropic:
                    result.append(
                        {**part, "source": {**source, "media_type": mime, "data": encoded_image}}
                    )
                else:
                    result.append(
                        {**part, "image_url": {"url": "data:" + mime + ";base64," + encoded_image}}
                    )
                changed = True
        except (ValueError, OSError, TypeError, Image.DecompressionBombError):
            result.append(part)
    return result, changed


def prepare_image_view(
    history: list[dict[str, Any]], offload: Callable
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Combine historical thumbnailing and the native offloader without touching pinned rows."""
    thumbnails = shrink_historical_images(history)
    pins = {index: row for index, row in enumerate(history) if is_pinned(row)}
    for index, row in pins.items():
        thumbnails[index] = {**row, "content": ""}
    view, stats = offload(thumbnails)
    for index, row in pins.items():
        view[index] = row
    return view, stats
