"""Environment construction for DSH-compatible local child launches.

Atlas' normal shell path uses ``child_process_env`` and its configurable
policy. This narrow adapter is for call sites that need DSH's stricter
inheritance boundary without changing the established Atlas default.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping


_SENSITIVE_NAME = re.compile(r"KEY|PASSWORD|SECRET|TOKEN", re.IGNORECASE)


def dsh_compatible_child_env(
    parent: Mapping[str, object] | None = None,
    explicit: Mapping[str, object] | None = None,
    *,
    platform_name: str | None = None,
) -> dict[str, str]:
    """Scrub inherited secrets and stale DSH identity before applying overrides.

    Inherited variables containing ``KEY``, ``PASSWORD``, ``SECRET`` or
    ``TOKEN`` and inherited ``DSH_*`` variables are omitted. Explicit values
    are applied last, so a trusted caller can deliberately provide a required
    credential or managed DSH identity. ``None`` removes a variable. Windows
    variable names are matched case-insensitively.
    """
    source = os.environ if parent is None else parent
    platform = os.name if platform_name is None else platform_name
    windows = platform in {"nt", "win32"}

    def key_id(value: str) -> str:
        return value.casefold() if windows else value

    env: dict[str, str] = {}
    for raw_key, raw_value in source.items():
        key = str(raw_key)
        if raw_value is None:
            continue
        if key.upper().startswith("DSH_") or _SENSITIVE_NAME.search(key):
            continue
        env[key] = str(raw_value)

    for raw_key, raw_value in (explicit or {}).items():
        key = str(raw_key)
        normalized = key_id(key)
        existing = next((item for item in env if key_id(item) == normalized), None)
        if existing is not None:
            del env[existing]
        if raw_value is not None:
            env[key] = str(raw_value)
    return env
