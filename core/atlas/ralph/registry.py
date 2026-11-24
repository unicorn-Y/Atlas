"""Process-wide default Ralph controller, plus the injection seam.

The HTTP router and the model-facing tool both need "the" controller for this
process.  They must not each build one: two controllers over the same root would
each own their own ``asyncio.Lock`` table and could tick the same task
concurrently.  Wiring code (or a test) installs the real controller with
:func:`set_controller`; the default is created lazily under ``DATA_ROOT/ralph``
with no runner attached, which is enough for inspection but makes ``tick`` fail
loudly until a runner is injected.
"""

from __future__ import annotations

import threading

from atlas.ralph.controller import RalphController

_LOCK = threading.Lock()
_CONTROLLER: RalphController | None = None


def get_controller() -> RalphController:
    """Return the process controller, creating the default one on demand."""
    global _CONTROLLER
    with _LOCK:
        if _CONTROLLER is None:
            from atlas.config import DATA_ROOT
            from atlas.ralph.store import RalphStore

            _CONTROLLER = RalphController(RalphStore(DATA_ROOT / "ralph"))
        return _CONTROLLER


def set_controller(controller: RalphController | None) -> RalphController | None:
    """Install ``controller`` as the process controller and return the previous one.

    Passing ``None`` resets to "not configured", so the next
    :func:`get_controller` call recreates the default lazily.  Tests use the
    return value to restore the previous controller.
    """
    global _CONTROLLER
    if controller is not None and not isinstance(controller, RalphController):
        raise TypeError("controller must be a RalphController or None")
    with _LOCK:
        previous = _CONTROLLER
        _CONTROLLER = controller
        return previous


def reset_controller() -> None:
    """Drop the cached controller (tests and shutdown paths)."""
    set_controller(None)
