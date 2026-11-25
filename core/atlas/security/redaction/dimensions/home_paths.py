"""Atlas home-path masking for diagnostic / export text leaving the process.

A diagnostics bundle, a status report or a chat reply that quotes a resolved
home path discloses the local account name and the installation layout
(``C:\\Users\\alice\\AppData\\Local\\Atlas\\config.yaml``). The redaction
boundary replaces the home directory itself with ``[atlas-home]`` and keeps the
file name, so the text stays useful.

Only the home directory is masked, never arbitrary user files: the patterns key
on an Atlas home segment (``.atlas`` / ``Atlas`` under the user profile or
``AppData``), on the resolved ``ATLAS_HOME`` value, and on the environment-variable
spellings of that home.
"""

from __future__ import annotations

import os
import re

_ATLAS_HOME_SEGMENT = r"(?:\.atlas|\.Atlas|Atlas(?:-Home)?|atlas-home)"

# Windows: C:\Users\<name>\AppData\(Local|Roaming)\Atlas, C:\Users\<name>\.atlas
_WIN_HOME_RE = re.compile(
    rf"(?i)(?:[A-Z]:[\\/](?:Users|Documents and Settings)[\\/][^\\/\s\"'<>|]+"
    rf"[\\/](?:AppData[\\/](?:Local|Roaming)[\\/])?{_ATLAS_HOME_SEGMENT})(?=[\\/]|$|[\s\"'<>|])"
)
# POSIX: ~/.atlas, /home/<name>/.atlas, /Users/<name>/.atlas, /root/.atlas
_POSIX_HOME_RE = re.compile(
    rf"(?i)(?:~|/(?:home|Users|root)/[^/\s\"'<>|]+)/{_ATLAS_HOME_SEGMENT}(?=/|$|[\s\"'<>|])"
)
# Environment spellings: %LOCALAPPDATA%\Atlas, $ATLAS_HOME, ${ATLAS_HOME}
_ENV_HOME_RE = re.compile(
    rf"(?i)(?:%LOCALAPPDATA%[\\/]{_ATLAS_HOME_SEGMENT}|\$\{{?ATLAS_HOME\}}?(?:[\\/]{_ATLAS_HOME_SEGMENT})?)"
)

PLACEHOLDER = "[atlas-home]"


def _resolved_home_variants() -> tuple[str, ...]:
    try:
        from atlas.engine.atlas_constants import get_atlas_home
        home = str(get_atlas_home())
    except Exception:  # health: an unresolvable home just narrows the pattern set
        return ()
    variants = {home, home.replace("\\", "/"), os.path.expanduser("~/.atlas")}
    return tuple(sorted((v for v in variants if v), key=len, reverse=True))


def redact_atlas_home_paths(text: str) -> str:
    """Replace the Atlas home directory in *text* with ``[atlas-home]``; the file name survives.

    Runs on diagnostic/export egress only (``redact_for_egress``), not on ordinary
    tool output or source files.
    """
    if not isinstance(text, str) or "atlas" not in text.lower():
        return text
    for home in _resolved_home_variants():
        if home and home in text:
            text = text.replace(home, PLACEHOLDER)
            text = text.replace(home.replace("\\", "/"), PLACEHOLDER)
    text = _ENV_HOME_RE.sub(PLACEHOLDER, text)
    text = _WIN_HOME_RE.sub(PLACEHOLDER, text)
    return _POSIX_HOME_RE.sub(PLACEHOLDER, text)


__all__ = ["PLACEHOLDER", "redact_atlas_home_paths"]