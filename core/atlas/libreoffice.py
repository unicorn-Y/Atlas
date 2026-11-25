"""Compatibility alias for the former standalone LibreOffice module.

All implementation now lives in :mod:`atlas.office.engine` and is consumed
through the unified :mod:`atlas.office` service. This module stays importable
because ``atlas.cli`` and ``atlas.agent.tool_node`` still call its legacy
function names; rebinding ``sys.modules`` keeps monkeypatch seams (and module
identity) working instead of duplicating wrappers.
"""

from __future__ import annotations

import sys as _sys

from atlas.office import engine as _engine

_sys.modules[__name__] = _engine
