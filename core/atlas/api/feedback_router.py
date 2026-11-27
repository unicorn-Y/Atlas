"""Message-level feedback: a like/dislike judgment, structured reasons, and an audit trail.

The renderer's message action row previously offered copy and branch only. Naming
a bad answer is what makes a retry actionable, so this router owns the durable
half of that surface:

* one current judgment per ``(conversation_id, message_id)`` pair, with an
  optional compare-and-set version so two windows cannot silently overwrite
  each other;
* reason tags and a bounded note (the note is stored, never copied into the
  audit rows);
* an optional **desensitized** trajectory summary id produced by the renderer
  for local debugging of the exact turn that was rated;
* an append-only audit list for ``/api/feedback/audit``.

Storage is one JSON document under ``DATA_ROOT/data/message-feedback.json``,
written through :func:`atlas.atomic_io.atomic_write_text`, so a crash mid-write
can never truncate the ledger. Endpoints are synchronous file operations behind
a process lock; the document is small (feedback is a human-paced action).

Mounting is deliberately not done here — ``atlas.server``/``application.py``
decides which routers ship in a given build, and Wave 8's integration owner
adds this one to that tuple.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from atlas import atomic_io

router = APIRouter(prefix="/api/feedback", tags=["feedback"])

RATING = Literal["positive", "negative"]

#: The reason taxonomy the renderer offers. Mirrors DSH's ``FeedbackCategory``
#: union so an exported record reads the same on both sides.
REASON_TAGS: tuple[str, ...] = (
    "task-result",
    "instruction-following",
    "product-interaction",
    "service-stability",
    "resource-cost",
    "security-privacy-permission",
    "other",
)
_REASON_SET = frozenset(REASON_TAGS)

MAX_NOTE = 2000
MAX_REASONS = len(REASON_TAGS)
MAX_RECORDS = 5000
MAX_AUDIT = 5000
DEFAULT_LIST_LIMIT = 200

#: ``traj_`` + 16..64 lowercase hex characters. The renderer hashes a summary;
#: the backend never recomputes it, it only refuses free-form payloads that
#: could smuggle transcript text through the "id" field.
_TRAJECTORY_ID_PREFIX = "traj_"
_TRAJECTORY_ID_MAX = 72

_lock = threading.RLock()

_DIAGNOSTIC_FIELDS = frozenset({"summary", "checks", "model_traces", "storage", "app_info"})
_FEEDBACK_CHANNELS = frozenset({"off", "github", "custom"})


def _diagnostics_preferences_path() -> Path:
    from atlas import config
    return Path(config.DATA_ROOT) / "data" / "feedback-diagnostics-preferences.json"


def _read_diagnostics_preferences() -> dict[str, Any]:
    path = _diagnostics_preferences_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    fields = value.get("diagnostic_fields", ["summary", "checks"])
    if not isinstance(fields, list):
        fields = ["summary", "checks"]
    return {
        "channel": value.get("channel") if isinstance(value.get("channel"), str) and value.get("channel") in _FEEDBACK_CHANNELS else "off",
        "custom_url": value.get("custom_url", "") if isinstance(value.get("custom_url", ""), str) else "",
        "diagnostic_fields": sorted({field for field in fields if isinstance(field, str) and field in _DIAGNOSTIC_FIELDS}),
        "local_export_enabled": value.get("local_export_enabled", True) is True,
        "network_upload_enabled": False,
    }


@router.get("/diagnostics-preferences")
async def get_diagnostics_preferences() -> dict[str, Any]:
    return _read_diagnostics_preferences()


@router.put("/diagnostics-preferences")
async def put_diagnostics_preferences(request: dict[str, Any]) -> dict[str, Any]:
    channel = request.get("channel", "off")
    fields = request.get("diagnostic_fields", ["summary", "checks"])
    custom_url = request.get("custom_url", "")
    if not isinstance(channel, str) or channel not in _FEEDBACK_CHANNELS or not isinstance(fields, list):
        raise HTTPException(status_code=422, detail="反馈偏好无效。")
    if any(not isinstance(field, str) or field not in _DIAGNOSTIC_FIELDS for field in fields):
        raise HTTPException(status_code=422, detail="诊断导出字段无效。")
    if not isinstance(custom_url, str) or len(custom_url) > 1000:
        raise HTTPException(status_code=422, detail="自定义反馈地址无效。")
    if custom_url and not re.fullmatch(r"https://[^\s]+", custom_url.strip(), flags=re.IGNORECASE):
        raise HTTPException(status_code=422, detail="自定义反馈地址必须使用 HTTPS。")
    payload = {
        "channel": channel,
        "custom_url": custom_url.strip() if channel == "custom" else "",
        "diagnostic_fields": sorted(set(fields)),
        "local_export_enabled": request.get("local_export_enabled", True) is True,
        "network_upload_enabled": False,
    }
    path = _diagnostics_preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_io.atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return _read_diagnostics_preferences()


def _path() -> Path:
    """Location of the feedback ledger. ``ATLAS_FEEDBACK_PATH`` wins for isolated runs."""
    override = os.environ.get("ATLAS_FEEDBACK_PATH", "").strip()
    if override:
        return Path(override)
    from atlas import config

    return Path(config.DATA_ROOT) / "data" / "message-feedback.json"


def _empty() -> dict[str, Any]:
    return {"version": 1, "items": {}, "audit": []}


def _as_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _load() -> dict[str, Any]:
    path = _path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取反馈账本失败：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # A corrupt ledger is preserved on disk (the write path replaces it) but
        # reads as empty so the UI stays usable; losing feedback is recoverable,
        # taking the whole route down is not.
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    items = data.get("items")
    audit = data.get("audit")
    return {
        "version": 1,
        "items": items if isinstance(items, dict) else {},
        "audit": audit if isinstance(audit, list) else [],
    }


def _save(data: dict[str, Any]) -> None:
    path = _path()
    try:
        atomic_io.atomic_write_text(
            path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
            create_parents=True,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入反馈账本失败：{exc}") from exc


def _key(conversation_id: str, message_id: str) -> str:
    return f"{conversation_id}\u0000{message_id}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _audit_row(event: str, item: dict[str, Any]) -> dict[str, Any]:
    """Audit copy of one mutation: identifiers and shape, never the note text."""
    note = item.get("note") or ""
    return {
        "id": str(uuid.uuid4()),
        "event": event,
        "at": _now(),
        "feedback_id": item.get("id"),
        "conversation_id": item.get("conversation_id"),
        "message_id": item.get("message_id"),
        "rating": item.get("rating"),
        "reasons": list(item.get("reasons") or []),
        "note_present": bool(note),
        "note_length": len(note),
        "trajectory_summary_id": item.get("trajectory_summary_id"),
        "version": item.get("version"),
    }


def _validate_trajectory_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if not text.startswith(_TRAJECTORY_ID_PREFIX) or len(text) > _TRAJECTORY_ID_MAX:
        raise ValueError("轨迹摘要 ID 必须形如 traj_<16-64 位十六进制>")
    digest = text[len(_TRAJECTORY_ID_PREFIX):]
    if len(digest) < 16 or len(digest) > 64:
        raise ValueError("轨迹摘要 ID 必须形如 traj_<16-64 位十六进制>")
    if any(character not in "0123456789abcdef" for character in digest):
        raise ValueError("轨迹摘要 ID 必须形如 traj_<16-64 位十六进制>")
    return text


class TrajectorySummary(BaseModel):
    """The only turn facts a negative rating may carry for local review.

    Deliberately structural: no message text, no tool arguments, no paths.
    Extra keys are rejected (``extra="forbid"``), so a caller cannot smuggle
    transcript content through a field the UI does not render.
    """

    model_config = {"extra": "forbid"}

    turn: int | None = Field(default=None, ge=0, le=100000)
    events: int = Field(default=0, ge=0, le=1000000)
    tools: list[str] = Field(default_factory=list, max_length=24)
    errors: int = Field(default=0, ge=0, le=100000)
    duration_ms: int | None = Field(default=None, ge=0)

    @field_validator("tools")
    @classmethod
    def _tool_names(cls, value: list[str]) -> list[str]:
        output: list[str] = []
        for name in value:
            text = _as_text(name)
            # Tool names are identifiers; a long or path-shaped string means
            # the caller put content where a name belongs.
            if not text or len(text) > 40 or "/" in text or "\\" in text:
                continue
            if text not in output:
                output.append(text)
        return output[:24]


class FeedbackPut(BaseModel):
    """One create-or-replace request for a message judgment."""

    model_config = {"extra": "forbid"}

    conversation_id: str = Field(min_length=1, max_length=200)
    message_id: str = Field(min_length=1, max_length=200)
    rating: RATING
    reasons: list[str] = Field(default_factory=list, max_length=MAX_REASONS)
    note: str = Field(default="", max_length=MAX_NOTE)
    run_id: str | None = Field(default=None, max_length=200)
    trajectory_summary_id: str | None = None
    trajectory_summary: TrajectorySummary | None = None
    expected_version: int | None = Field(default=None, ge=1)

    @field_validator("reasons")
    @classmethod
    def _reasons_known(cls, value: list[str]) -> list[str]:
        output: list[str] = []
        for reason in value:
            text = _as_text(reason)
            if text not in _REASON_SET:
                raise ValueError(f"未知的反馈原因标签：{text or '<empty>'}")
            if text not in output:
                output.append(text)
        return output

    @field_validator("note")
    @classmethod
    def _note_clean(cls, value: str) -> str:
        text = value.strip()
        if len(text) > MAX_NOTE:
            raise ValueError(f"补充说明最多 {MAX_NOTE} 个字符")
        return text

    @field_validator("trajectory_summary_id")
    @classmethod
    def _trajectory_shape(cls, value: str | None) -> str | None:
        return _validate_trajectory_id(value)

    @model_validator(mode="after")
    def _negative_owns_reasons(self) -> "FeedbackPut":
        # Reasons explain a complaint. Recording them on a like would make the
        # audit statistics meaningless, so positive feedback keeps its note and
        # drops the taxonomy.
        if self.rating == "positive":
            self.reasons = []
        return self


class FeedbackDelete(BaseModel):
    model_config = {"extra": "forbid"}

    conversation_id: str = Field(min_length=1, max_length=200)
    message_id: str = Field(min_length=1, max_length=200)
    expected_version: int | None = Field(default=None, ge=1)


def _put_locked(payload: FeedbackPut) -> dict[str, Any]:
    data = _load()
    items: dict[str, Any] = data["items"]
    key = _key(payload.conversation_id, payload.message_id)
    current = items.get(key) if isinstance(items.get(key), dict) else None
    if payload.expected_version is not None:
        actual = int(current.get("version") or 0) if current else 0
        if payload.expected_version != actual:
            raise HTTPException(
                status_code=409,
                detail={"code": "version-conflict", "current": current, "actual_version": actual},
            )
    version = int(current.get("version") or 0) + 1 if current else 1
    item: dict[str, Any] = {
        "id": str(current.get("id")) if current and current.get("id") else str(uuid.uuid4()),
        "conversation_id": payload.conversation_id,
        "message_id": payload.message_id,
        "rating": payload.rating,
        "reasons": payload.reasons,
        "note": payload.note,
        "run_id": payload.run_id,
        "trajectory_summary_id": payload.trajectory_summary_id,
        "trajectory_summary": (
            payload.trajectory_summary.model_dump() if payload.trajectory_summary else None
        ),
        "version": version,
        "created_at": current.get("created_at") if current and current.get("created_at") else _now(),
        "updated_at": _now(),
    }
    items[key] = item
    # Oldest-first eviction keeps the newest MAX_RECORDS items by updated_at.
    if len(items) > MAX_RECORDS:
        ordered = sorted(items.items(), key=lambda pair: str(pair[1].get("updated_at") or ""))
        for stale_key, _value in ordered[: len(items) - MAX_RECORDS]:
            items.pop(stale_key, None)
    audit: list[Any] = data["audit"]
    audit.append(_audit_row("put", item))
    if len(audit) > MAX_AUDIT:
        del audit[: len(audit) - MAX_AUDIT]
    _save(data)
    return item


def _delete_locked(payload: FeedbackDelete) -> dict[str, Any]:
    data = _load()
    items: dict[str, Any] = data["items"]
    key = _key(payload.conversation_id, payload.message_id)
    current = items.get(key)
    if not isinstance(current, dict):
        raise HTTPException(status_code=404, detail={"code": "target-not-found"})
    if payload.expected_version is not None and payload.expected_version != int(current.get("version") or 0):
        raise HTTPException(
            status_code=409,
            detail={"code": "version-conflict", "current": current,
                    "actual_version": int(current.get("version") or 0)},
        )
    items.pop(key, None)
    data["audit"].append(_audit_row("delete", current))
    if len(data["audit"]) > MAX_AUDIT:
        del data["audit"][: len(data["audit"]) - MAX_AUDIT]
    _save(data)
    return current


@router.get("")
async def list_feedback(
    conversation_id: str | None = Query(default=None, max_length=200),
    message_id: str | None = Query(default=None, max_length=200),
    rating: str | None = Query(default=None, pattern="^(positive|negative)$"),
    limit: int = Query(default=DEFAULT_LIST_LIMIT, ge=1, le=1000),
) -> dict[str, Any]:
    """Current judgments, newest first. Filters compose."""
    with _lock:
        data = _load()
    items = [item for item in data["items"].values() if isinstance(item, dict)]
    if conversation_id:
        items = [item for item in items if item.get("conversation_id") == conversation_id]
    if message_id:
        items = [item for item in items if item.get("message_id") == message_id]
    if rating:
        items = [item for item in items if item.get("rating") == rating]
    items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return {"items": items[:limit], "count": len(items)}


@router.get("/audit")
async def feedback_audit(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
    """Append-only mutations plus aggregate counts for the Inspector audit view."""
    with _lock:
        data = _load()
    audit = [row for row in data["audit"] if isinstance(row, dict)]
    items = [item for item in data["items"].values() if isinstance(item, dict)]
    by_reason: dict[str, int] = {tag: 0 for tag in REASON_TAGS}
    for item in items:
        for reason in item.get("reasons") or []:
            if reason in by_reason:
                by_reason[reason] += 1
    return {
        "total_events": len(audit),
        "total_items": len(items),
        "positive": sum(1 for item in items if item.get("rating") == "positive"),
        "negative": sum(1 for item in items if item.get("rating") == "negative"),
        "by_reason": by_reason,
        "trajectory_linked": sum(1 for item in items if item.get("trajectory_summary_id")),
        "items": list(reversed(audit))[:limit],
    }


@router.put("")
async def put_feedback(payload: FeedbackPut) -> dict[str, Any]:
    """Create or replace one message's judgment.

    ``expected_version`` implements DSH's compare-and-set: a stale writer gets
    ``409`` with the authoritative item instead of overwriting a newer rating.
    """
    with _lock:
        return _put_locked(payload)


@router.delete("")
async def delete_feedback(
    conversation_id: str = Query(min_length=1, max_length=200),
    message_id: str = Query(min_length=1, max_length=200),
    expected_version: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    """Retract one message's judgment. The response is the record that was removed."""
    with _lock:
        return _delete_locked(FeedbackDelete(
            conversation_id=conversation_id,
            message_id=message_id,
            expected_version=expected_version,
        ))
