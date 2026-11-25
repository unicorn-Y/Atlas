"""Context pin metadata helpers; pins are identity based and survive copy-on-write compaction."""

from collections.abc import Iterable, Mapping
from typing import Any

PIN_KEY = "_atlas_context_pin"


def pin_message(message: Mapping[str, Any], pin_id: str | None = None) -> dict[str, Any]:
    result = dict(message)
    result[PIN_KEY] = pin_id or str(message.get("id") or message.get("_row_id") or "")
    if not result[PIN_KEY]:
        raise ValueError("pinned message needs a stable id")
    return result


def is_pinned(message: Any) -> bool:
    if not isinstance(message, Mapping):
        return False
    if message.get(PIN_KEY) or message.get("context_pin") or message.get("pinned"):
        return True
    for key in ("metadata", "display_metadata"):
        metadata = message.get(key)
        if isinstance(metadata, Mapping) and any(
            metadata.get(name) for name in (PIN_KEY, "context_pin", "pinned", "pin")
        ):
            return True
    return False


def first_pin_index(messages: Iterable[Mapping[str, Any]]) -> int | None:
    """Earliest pinned row; retaining its entire suffix preserves pins without changing tail counts."""
    return next((index for index, message in enumerate(messages) if is_pinned(message)), None)
