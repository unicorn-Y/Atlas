"""Configuration/state documents and URL rules for the Google Meet notetaker.

The meeting bot is a detached subprocess reached only through files: the parent
writes ``config.json`` and reads ``status.json`` / ``transcript.txt``.  Every
document is a plain JSON object written atomically, so a partially written file
is never observed.

Only full ``https://meet.google.com/<code>`` links are accepted: no short links,
no other hosts, no plain HTTP.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from atlas.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)

MEETING_HOST = "meet.google.com"

STATE_JOINING = "joining"
STATE_JOINED = "joined"
STATE_TRANSCRIBING = "transcribing"
STATE_LEAVING = "leaving"
STATE_ENDED = "ended"
STATE_FAILED = "failed"
ALL_STATES = (
    STATE_JOINING,
    STATE_JOINED,
    STATE_TRANSCRIBING,
    STATE_LEAVING,
    STATE_ENDED,
    STATE_FAILED,
)

#: Disclaimer every tool response carries: joining a meeting may record audio.
MEETING_NOTICE = (
    "加入后会议可能被转写，请确保已获得参会者同意并遵守当地法律。"
    " Joining may record a transcript; confirm every participant consents and "
    "that applicable recording law is followed."
)

_MEETING_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,}$")


class MeetingUrlError(ValueError):
    """Raised when a URL is not a direct meet.google.com meeting link."""


class MeetingAlreadyActive(RuntimeError):  # noqa: N818 - contract name
    """Another meeting bot is already running (``.active.json`` guard)."""

    def __init__(self, active: dict[str, Any] | None = None) -> None:
        super().__init__("another meeting is already active")
        self.active = dict(active or {})


def validate_meeting_url(url: str) -> str:
    """Return the normalized URL or raise :class:`MeetingUrlError`."""
    raw = str(url or "").strip()
    if not raw:
        raise MeetingUrlError("meeting_url is required")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise MeetingUrlError(f"invalid meeting_url: {exc}") from exc
    if parts.scheme.lower() != "https":
        raise MeetingUrlError("meeting_url must use https")
    if (parts.hostname or "").lower() != MEETING_HOST:
        raise MeetingUrlError("meeting_url host must be meet.google.com")
    if parts.username or parts.password:
        raise MeetingUrlError("meeting_url must not embed credentials")
    if port not in (None, 443):
        raise MeetingUrlError("meeting_url must not use a custom port")
    code = parts.path.strip("/")
    if not code or "/" in code:
        raise MeetingUrlError("meeting_url must point at one meeting code")
    if not _MEETING_CODE_RE.match(code):
        raise MeetingUrlError("meeting_url has an invalid meeting code")
    return raw


def meeting_code(url: str) -> str:
    """Path segment of an already-validated meeting URL."""
    return urlsplit(str(url)).path.strip("/")


def read_json(path: str | Path) -> dict[str, Any] | None:
    """Parsed JSON object from *path*, or ``None`` when missing/corrupt."""
    target = Path(path)
    try:
        if not target.is_file():
            return None
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        logger.debug("could not read meeting JSON %s", target, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: str | Path, data: dict[str, Any]) -> None:
    """Atomically replace *path* with the JSON serialization of *data*."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def write_text_atomic(path: str | Path, text: str) -> None:
    """Atomically replace *path* with *text* (used for control files)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, str(text))


def default_data_dir() -> Path:
    """Meetings root: ``$ATLAS_MEETINGS_DIR``, else the Atlas data directory."""
    override = os.environ.get("ATLAS_MEETINGS_DIR")
    if override:
        return Path(override)
    try:
        from atlas.config import get_config

        return get_config().db_path.parent / "meetings"
    except Exception:
        logger.debug("falling back to ATLAS_DATA_DIR for the meetings root", exc_info=True)
        root = os.environ.get("ATLAS_DATA_DIR")
        return (Path(root) if root else Path.home() / ".atlas") / "meetings"


@dataclass(slots=True)
class MeetConfig:
    """Subprocess configuration written to ``<run_dir>/config.json``."""

    meeting_url: str
    run_dir: str
    run_id: str
    duration_limit_s: int = 3600
    backend: str = "auto"
    guest_name: str = "Atlas Notetaker"
    status_path: str = ""
    transcript_path: str = ""
    active_path: str = ""
    control_path: str = ""
    token: str = ""
    parent_pid: int = 0
    caption_interval_s: float = 0.1
    join_hold_s: float = 0.2
    max_caption_lines: int = 2000
    headed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MeetConfig:
        known = {field_name for field_name in cls.__dataclass_fields__}
        values = {key: value for key, value in (data or {}).items() if key in known}
        return cls(**values)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ActiveMeeting:
    """The single-active guard record (``.active.json``)."""

    run_id: str
    meeting_url: str
    started_at: float
    status_path: str
    transcript_path: str
    token: str
    pid: int = 0
    child_pid: int = 0
    backend: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActiveMeeting:
        return cls(
            run_id=str(data.get("run_id") or ""),
            meeting_url=str(data.get("meeting_url") or ""),
            started_at=float(data.get("started_at") or 0.0),
            status_path=str(data.get("status_path") or ""),
            transcript_path=str(data.get("transcript_path") or ""),
            token=str(data.get("token") or ""),
            pid=int(data.get("pid") or 0),
            child_pid=int(data.get("child_pid") or 0),
            backend=str(data.get("backend") or ""),
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class StatusDoc:
    """Worker heartbeat document (``status.json``)."""

    state: str = STATE_JOINING
    detail: str = ""
    run_id: str = ""
    meeting_url: str = ""
    updated_at: float = 0.0
    transcript_lines: int = 0
    elapsed_s: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusDoc:
        known = {field_name for field_name in cls.__dataclass_fields__}
        values = {key: value for key, value in (data or {}).items() if key in known}
        return cls(**values)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


__all__ = [
    "ALL_STATES",
    "ActiveMeeting",
    "MEETING_HOST",
    "MEETING_NOTICE",
    "MeetConfig",
    "MeetingAlreadyActive",
    "MeetingUrlError",
    "STATE_ENDED",
    "STATE_FAILED",
    "STATE_JOINED",
    "STATE_JOINING",
    "STATE_LEAVING",
    "STATE_TRANSCRIBING",
    "StatusDoc",
    "default_data_dir",
    "meeting_code",
    "read_json",
    "validate_meeting_url",
    "write_json_atomic",
    "write_text_atomic",
]
