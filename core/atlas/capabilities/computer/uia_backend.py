"""Compatibility alias for the pywinauto UIA window listing.

The read-only helper now lives in :mod:`atlas.cua.drivers.windows` beside the
native Windows driver, so the old capabilities package no longer starts a
second automation stack.
"""

from __future__ import annotations

from atlas.cua.drivers.windows import pywinauto_list_windows as list_windows

__all__ = ["list_windows"]
