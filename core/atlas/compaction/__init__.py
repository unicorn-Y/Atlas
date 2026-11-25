"""Unified compaction, tool-result pruning, and spill policy (PACK-22).

This package is the stable, dependency-light seam ``ContextManager`` calls:

* :mod:`atlas.compaction.pruner` — DSH ``compaction-tool-result-pruner`` parity:
  deterministic head/middle/tail pruning of oversized tool results.
* :mod:`atlas.compaction.archive` — exact watermark accounting for an in-place
  archive: the boundary is the newest row the compressor actually held, never
  the current maximum row id, so a row that arrived after the snapshot can not
  be archived unseen (zero watermark gap).
* :mod:`atlas.compaction.spill_policy` — DSH ``spill-policy`` budget retention:
  one content-addressed write plus a durable handle, previews built from the
  handle/store instead of re-encoding the payload.

The modules intentionally avoid importing the kernel so they can be unit-tested
and reused by other surfaces.
"""

from __future__ import annotations

from atlas.compaction.archive import (
    ArchiveWatermark,
    GapReport,
    archive_watermark,
    boundary_watermark_from_held,
    exact_boundary_watermark,
    held_row_ids,
    verify_zero_gap,
)
from atlas.compaction.pruner import (
    PRUNE_MARKER,
    PruneConfig,
    PruneOutcome,
    content_char_count,
    prune_content,
    prune_history,
    resolve_prune_config,
)
from atlas.compaction.spill_policy import (
    ClipResult,
    mask_tool_output,
    preview_from_handle,
    render_clip_preview,
    render_mask_preview,
    retain_head_tail,
    spill_clip_tool_output,
)

__all__ = [
    "ArchiveWatermark",
    "ClipResult",
    "GapReport",
    "PRUNE_MARKER",
    "PruneConfig",
    "PruneOutcome",
    "archive_watermark",
    "boundary_watermark_from_held",
    "content_char_count",
    "exact_boundary_watermark",
    "held_row_ids",
    "mask_tool_output",
    "preview_from_handle",
    "prune_content",
    "prune_history",
    "render_clip_preview",
    "render_mask_preview",
    "resolve_prune_config",
    "retain_head_tail",
    "spill_clip_tool_output",
    "verify_zero_gap",
]
