"""Pure credential selection strategies for the Atlas credential pool.

Ported behaviour from NousResearch/hermes-agent@663362680b6ffa4fbffeb58f6682564239a1953b
``agent/credential_pool_selection.py`` and ``agent/credential_pool.py``
(strategy constants + ``_strategy_pick`` / ``_record_pick``), reduced to pure
functions so the pool's pick and record steps stay testable without storage:

* ``fill_first`` — the settings order, first available entry (default);
* ``round_robin`` — the same pick, then the chosen entry moves to the back so
  the next selection prefers its siblings;
* ``least_used`` — the available entry with the smallest ``request_count``;
* ``random`` — uniform choice from an injected ``random.Random``.

Nothing here mutates an entry, persists state, or knows about providers.
"""

from __future__ import annotations

import random
from typing import Any, Sequence

__all__ = [
    "STRATEGY_FILL_FIRST",
    "STRATEGY_LEAST_USED",
    "STRATEGY_RANDOM",
    "STRATEGY_ROUND_ROBIN",
    "SUPPORTED_STRATEGIES",
    "normalize_strategy",
    "pick_entry",
    "reorder_after_pick",
]

STRATEGY_FILL_FIRST = "fill_first"
STRATEGY_ROUND_ROBIN = "round_robin"
STRATEGY_LEAST_USED = "least_used"
STRATEGY_RANDOM = "random"
SUPPORTED_STRATEGIES = frozenset({
    STRATEGY_FILL_FIRST, STRATEGY_ROUND_ROBIN, STRATEGY_LEAST_USED, STRATEGY_RANDOM,
})


def normalize_strategy(value: Any) -> str:
    """A supported strategy name, else ``fill_first`` (never raises)."""
    normalized = str(value or "").strip().lower()
    return normalized if normalized in SUPPORTED_STRATEGIES else STRATEGY_FILL_FIRST


def pick_entry(
    available: Sequence[Any], strategy: str, *, rng: random.Random | None = None,
) -> Any | None:
    """The entry ``strategy`` would pick from ``available`` (ordered candidates).

    Pure: reads ``request_count`` only for ``least_used``. ``rng`` makes the
    ``random`` strategy deterministic in tests; production passes ``None``.
    """
    if not available:
        return None
    normalized = normalize_strategy(strategy)
    if normalized == STRATEGY_RANDOM:
        return (rng or random).choice(list(available))
    if normalized == STRATEGY_LEAST_USED and len(available) > 1:
        return min(available, key=lambda entry: int(getattr(entry, "request_count", 0) or 0))
    return available[0]


def reorder_after_pick(entries: Sequence[Any], chosen_id: str) -> list[Any]:
    """``entries`` with ``chosen_id`` moved to the back (round-robin rotation).

    Untouched when the id is absent or already last. Returns a new list; the
    caller owns whether the order is persisted.
    """
    chosen = [entry for entry in entries if getattr(entry, "id", None) == str(chosen_id)]
    if not chosen:
        return list(entries)
    rotated = [entry for entry in entries if getattr(entry, "id", None) != str(chosen_id)]
    rotated.extend(chosen)
    return rotated