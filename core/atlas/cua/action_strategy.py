"""Input-strategy selection for native Computer Use.

ZCode's CUA chooses between an accessibility (UIA/AX) delivery and a raw
input-event delivery per action.  Atlas exposes both backends:

* the native Windows driver sends real mouse/keyboard events;
* the optional CUA SDK/MCP backend delivers element-addressed UIA actions
  (``set_value``, background click).

This module owns the decision so the tool facade, tests and future drivers use
one fail-closed contract:

``strategy="auto"``     element-addressed actions prefer accessibility; every
                        other action prefers events, then may fall back.
``strategy="a11y"``     requires an addressed element and an available backend;
                        otherwise it fails -- it never silently degrades.
``strategy="event"``    always sends real input events.
"""

from __future__ import annotations

from typing import Any

from .errors import CUA_DRIVER_UNSUPPORTED, CUA_INVALID_ARGUMENT, CuaError

STRATEGIES = frozenset({"auto", "a11y", "event"})
DELIVERY_MODES = frozenset({"event", "a11y-background", "a11y-foreground"})


def normalize_strategy(value: Any) -> str:
    strategy = str(value or "auto").strip().lower()
    if strategy not in STRATEGIES:
        raise CuaError(
            CUA_INVALID_ARGUMENT,
            f"Unsupported input strategy {strategy!r}; use auto, a11y or event.",
            details={"strategy": strategy},
        )
    return strategy


def requires_element(action: str) -> bool:
    """Actions whose accessibility delivery only makes sense on an element."""
    return str(action) in {
        "click", "double_click", "type", "set_value", "select_text",
        "perform_secondary_action",
    }


def plan_input_strategy(
    action: str,
    *,
    element_addressed: bool,
    a11y_available: bool,
    requested: Any = "auto",
) -> dict[str, Any]:
    """Choose the ordered delivery attempts for one input action.

    Returns ``{"strategy", "delivery", "attempts", "fallback_allowed"}`` where
    attempts are ordered: the first is used, later ones only after an explicit
    ``background_unavailable``-style failure (never after a permission/denial
    error).
    """
    strategy = normalize_strategy(requested)
    action = str(action)
    wants_element = requires_element(action)
    if strategy == "event":
        return {
            "strategy": strategy, "delivery": "event", "attempts": ["event"],
            "fallback_allowed": False, "element_addressed": bool(element_addressed),
        }
    if strategy == "a11y":
        if not wants_element:
            raise CuaError(
                CUA_INVALID_ARGUMENT,
                f"Action {action!r} does not support an accessibility-only strategy.",
                details={"action": action, "strategy": strategy},
            )
        if not element_addressed:
            raise CuaError(
                CUA_INVALID_ARGUMENT,
                f"Action {action!r} with strategy='a11y' requires an element token or index.",
                details={"action": action, "strategy": strategy},
            )
        if not a11y_available:
            raise CuaError(
                CUA_DRIVER_UNSUPPORTED,
                "No accessibility (UIA/SDK) backend is available for this action; "
                "use strategy='event' to send real input.",
                details={"action": action, "strategy": strategy},
            )
        return {
            "strategy": strategy, "delivery": "a11y-background",
            "attempts": ["a11y-background", "a11y-foreground"],
            "fallback_allowed": True, "element_addressed": True,
        }
    # auto: element-addressed actions use accessibility when a backend exists;
    # coordinate/free-form actions stay on real input events.
    if wants_element and element_addressed and a11y_available:
        return {
            "strategy": strategy, "delivery": "a11y-background",
            "attempts": ["a11y-background", "a11y-foreground", "event"],
            "fallback_allowed": True, "element_addressed": True,
        }
    return {
        "strategy": strategy, "delivery": "event", "attempts": ["event"],
        "fallback_allowed": False, "element_addressed": bool(element_addressed),
    }


__all__ = [
    "DELIVERY_MODES",
    "STRATEGIES",
    "normalize_strategy",
    "plan_input_strategy",
    "requires_element",
]