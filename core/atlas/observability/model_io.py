"""Optional, bounded and redacted model request/response trajectory.

This mirrors ZCode's ``model-io-*.jsonl`` debug records: every model attempt can
leave one JSON line containing the provider-visible input messages, the streamed
output, reasoning text, tool calls, usage, attempt number, finish reason and the
call source (main session, compaction, subagent, title generation, ...).

The feature is **off by default**. Users opt in from Settings -> Diagnostics
(``diagnostics.model_io_enabled`` in ``data/user-settings.json``) or with
``ATLAS_MODEL_IO=1``. Two properties are non-negotiable:

* **Bounded** — one record is capped (``MAX_RECORD_BYTES``), every text field is
  clipped, image payloads are omitted, the active file rotates at
  ``MAX_FILE_BYTES`` and only ``MAX_FILES`` files survive; older files are
  pruned after ``RETENTION_DAYS``.
* **Redacted** — credential-shaped strings (``sk-…``, ``Bearer …``,
  ``api_key=…``) and values of credential-named fields are masked, and known
  named secrets are replaced before anything reaches disk. Nothing leaves the
  machine.

Records are written as one JSON object per line to
``DATA_ROOT/data/model-io/model-io.jsonl`` (rotated files:
``model-io.1.jsonl`` …). The reader only scans a bounded tail, so a corrupted or
oversized file cannot exhaust the API's memory.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from atlas import secrets_store
from atlas.config import DATA_ROOT, load_user_settings, save_user_settings

SCHEMA_VERSION = 1
RECORD_TYPE = "model_io"

#: One active file, rotated at this size. With two backups the directory is
#: bounded at ~96 MiB even if a provider streams huge responses continuously.
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_FILES = 3
RETENTION_DAYS = 7
#: One serialised record may never exceed this; oversized records are shrunk
#: deterministically before the write.
MAX_RECORD_BYTES = 256 * 1024
MAX_RECORD_MESSAGES = 60
MAX_TEXT_CHARS = 32_000
MAX_PREVIEW_CHARS = 2_000
MAX_TOOL_CALLS = 40
MAX_TOOL_NAMES = 100
MAX_USAGE_KEYS = 40
MAX_LIST_LIMIT = 500
DEFAULT_LIST_LIMIT = 200
MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_SCAN_FILES = 6
MAX_SEARCH_SNIPPETS = 5
SEARCH_SNIPPET_CHARS = 240
ENABLED_CACHE_SECONDS = 3.0
SECRET_CACHE_SECONDS = 60.0

_LOCK = threading.RLock()
_ENABLED_CACHE: tuple[float, bool] | None = None
_SECRET_CACHE: tuple[float, tuple[str, ...]] | None = None
_LAST_PRUNE = 0.0

#: A credential *field* is masked by its name. Structural identifiers such as
#: ``session_id`` are explicitly not credential names even though they contain
#: the substring "session".
_CREDENTIAL_KEY = re.compile(
    r"(?i)(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"authorization|password|passwd|secret|credential|cookie|private[_-]?key|"
    r"client[_-]?secret|bearer|(?:^|[._-])key$)"
)

#: Fields that must never be interpreted as credentials even if their name
#: contains a hint word (``session_id`` / ``signature`` style false positives).
_SAFE_KEYS = frozenset(
    {
        "id",
        "request_id",
        "requestid",
        "run_id",
        "runid",
        "session_id",
        "sessionid",
        "turn_id",
        "turnid",
        "trace_id",
        "traceid",
        "tool_call_id",
        "toolcallid",
        "call_id",
        "callid",
        "message_id",
        "messageid",
        "type",
        "role",
        "name",
        "model",
        "model_id",
        "modelid",
        "provider",
        "provider_id",
        "providerid",
        "finish_reason",
        "finishreason",
        "status",
        "source",
        "query_source",
    }
)


def model_io_dir() -> Path:
    """Directory holding all trajectory JSONL files (never user-specified)."""
    return DATA_ROOT / "data" / "model-io"


def _active_path() -> Path:
    return model_io_dir() / "model-io.jsonl"


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def is_enabled() -> bool:
    """Whether raw model IO capture is currently opted in.

    Environment variable wins over the persisted preference so a one-off
    debugging session does not need a settings write. The result is cached for a
    few seconds because every model attempt checks it.
    """
    env = os.environ.get("ATLAS_MODEL_IO")
    if env is not None:
        return _truthy(env)
    global _ENABLED_CACHE
    now = time.monotonic()
    with _LOCK:
        if _ENABLED_CACHE is not None and now - _ENABLED_CACHE[0] < ENABLED_CACHE_SECONDS:
            return _ENABLED_CACHE[1]
    try:
        diagnostics = load_user_settings().get("diagnostics")
        enabled = bool(isinstance(diagnostics, dict) and diagnostics.get("model_io_enabled"))
    except (OSError, ValueError, TypeError):
        enabled = False
    with _LOCK:
        _ENABLED_CACHE = (now, enabled)
    return enabled


def set_enabled(enabled: bool) -> dict[str, Any]:
    """Persist the opt-in toggle and return the fresh settings payload."""
    settings = load_user_settings()
    diagnostics = settings.get("diagnostics")
    diagnostics = dict(diagnostics) if isinstance(diagnostics, dict) else {}
    diagnostics["model_io_enabled"] = bool(enabled)
    settings["diagnostics"] = diagnostics
    save_user_settings(settings)
    global _ENABLED_CACHE
    with _LOCK:
        _ENABLED_CACHE = (time.monotonic(), bool(enabled))
    return settings_payload()


def settings_payload() -> dict[str, Any]:
    """Small, path-bearing payload for the local settings UI only."""
    return {
        "enabled": is_enabled(),
        "directory": str(model_io_dir()),
        "max_file_bytes": MAX_FILE_BYTES,
        "max_files": MAX_FILES,
        "retention_days": RETENTION_DAYS,
        "max_record_bytes": MAX_RECORD_BYTES,
        "list_limit": MAX_LIST_LIMIT,
        "local_only": True,
        "secrets_included": False,
    }


def _registered_secret_values() -> tuple[str, ...]:
    """Named secret values known to the secrets store, cached briefly.

    ``secrets_store.redact`` re-reads the store for every string; a single
    trajectory record can contain hundreds of strings, so we fetch the values
    once per record instead (and cache across records for a minute).
    """
    global _SECRET_CACHE
    now = time.monotonic()
    with _LOCK:
        if _SECRET_CACHE is not None and now - _SECRET_CACHE[0] < SECRET_CACHE_SECONDS:
            return _SECRET_CACHE[1]
    values: list[str] = []
    try:
        for item in secrets_store.list_secrets():
            value = secrets_store.resolve_secret(str(item.get("name") or ""))
            if value and len(value) >= 4:
                values.append(value)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        values = []
    result = tuple(dict.fromkeys(values))
    with _LOCK:
        _SECRET_CACHE = (now, result)
    return result


def _redact_text(text: str) -> str:
    try:
        text = secrets_store.scrub_bare_tokens(text)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        pass
    for secret in _registered_secret_values():
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断 {len(text) - limit} 字符）"


class _Projector:
    """Builds the bounded, redacted projection of one record."""

    def __init__(self) -> None:
        self.truncated = False

    def text(self, value: Any, limit: int = MAX_TEXT_CHARS) -> str:
        raw = "" if value is None else str(value)
        redacted = _redact_text(raw)
        if len(redacted) > limit:
            self.truncated = True
        return _clip(redacted, limit)

    def value(self, value: Any, key: str = "", depth: int = 0, limit: int = MAX_TEXT_CHARS) -> Any:
        if depth > 6:
            self.truncated = True
            return "…"
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            items = list(value.items())
            if len(items) > 80:
                self.truncated = True
            for name, item in items[:80]:
                name_text = str(name)
                if name_text.casefold() not in _SAFE_KEYS and _CREDENTIAL_KEY.search(name_text):
                    result[name_text] = "[REDACTED]"
                else:
                    result[name_text] = self.value(
                        item,
                        f"{key}.{name_text}" if key else name_text,
                        depth + 1,
                        limit,
                    )
            return result
        if isinstance(value, (list, tuple)):
            items = list(value)
            if len(items) > 60:
                self.truncated = True
            return [self.value(item, key, depth + 1, limit) for item in items[:60]]
        if isinstance(value, str):
            return self.text(value, limit)
        if value is None or isinstance(value, (int, float, bool)):
            return value
        return self.text(value, limit)

    def content_parts(self, content: Any) -> dict[str, Any]:
        if isinstance(content, str):
            return {"content": self.text(content)}
        if isinstance(content, (list, tuple)):
            parts: list[dict[str, Any]] = []
            if len(content) > 60:
                self.truncated = True
            for part in list(content)[:60]:
                if not isinstance(part, dict):
                    parts.append({"type": "unknown", "text": self.text(part, 4_000)})
                    continue
                part_type = str(part.get("type") or "")
                image_payload = any(
                    str(key).casefold() in {"data", "image_url", "url", "base64", "source"}
                    and str(value)
                    .lstrip()
                    .casefold()
                    .startswith(("data:image", "data:application"))
                    for key, value in part.items()
                )
                if part_type in {"image", "image_url", "input_image"} or image_payload:
                    parts.append(
                        {
                            "type": "image",
                            "media_type": self.text(
                                part.get("media_type") or part.get("mimeType") or "", 120
                            )
                            or None,
                            "omitted": True,
                        }
                    )
                    continue
                if part_type in {"tool-call", "tool_use", "tool_call"}:
                    parts.append(
                        {
                            "type": "tool-call",
                            "tool_call_id": self.text(
                                part.get("toolCallId")
                                or part.get("tool_call_id")
                                or part.get("id")
                                or "",
                                200,
                            ),
                            "tool_name": self.text(
                                part.get("toolName")
                                or part.get("tool_name")
                                or part.get("name")
                                or "",
                                200,
                            ),
                            "input": self.value(
                                part.get("input")
                                if part.get("input") is not None
                                else part.get("args"),
                                limit=8_000,
                            ),
                        }
                    )
                    continue
                if part_type in {"tool-result", "tool_result"}:
                    parts.append(
                        {
                            "type": "tool-result",
                            "tool_call_id": self.text(
                                part.get("toolCallId") or part.get("tool_call_id") or "",
                                200,
                            ),
                            "tool_name": self.text(
                                part.get("toolName") or part.get("tool_name") or "",
                                200,
                            ),
                            "output": self.value(
                                part.get("output")
                                if part.get("output") is not None
                                else part.get("result"),
                                limit=8_000,
                            ),
                            "is_error": bool(part.get("isError") or part.get("is_error")),
                        }
                    )
                    continue
                if part_type in {"reasoning", "thinking"}:
                    parts.append(
                        {
                            "type": "reasoning",
                            "text": self.text(part.get("text") or part.get("thinking") or ""),
                        }
                    )
                    continue
                if part_type in {"text", ""}:
                    parts.append(
                        {
                            "type": "text",
                            "text": self.text(part.get("text") or part.get("content") or ""),
                        }
                    )
                    continue
                parts.append({"type": part_type, "value": self.value(part, limit=4_000)})
            return {"parts": parts}
        if isinstance(content, dict):
            return {"content": self.value(content, limit=8_000)}
        if content is None:
            return {"content": ""}
        return {"content": self.text(content, 8_000)}

    def message(self, message: Any) -> dict[str, Any]:
        if not isinstance(message, dict):
            return {"role": "unknown", "content": self.text(message, 8_000)}
        result: dict[str, Any] = {"role": self.text(message.get("role") or "unknown", 40)}
        for field in ("name", "tool_call_id", "tool_name"):
            if message.get(field):
                result[field] = self.text(message[field], 200)
        result.update(self.content_parts(message.get("content")))
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        if reasoning:
            result["reasoning"] = self.text(reasoning)
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            projected: list[dict[str, Any]] = []
            if len(tool_calls) > MAX_TOOL_CALLS:
                self.truncated = True
            for call in tool_calls[:MAX_TOOL_CALLS]:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                projected.append(
                    {
                        "id": self.text(call.get("id") or "", 200),
                        "name": self.text(function.get("name") or call.get("name") or "", 200),
                        "arguments": self.value(
                            function.get("arguments")
                            if function.get("arguments") is not None
                            else call.get("arguments"),
                            limit=8_000,
                        ),
                    }
                )
            result["tool_calls"] = projected
        return result

    def usage(self, usage: Any) -> dict[str, Any]:
        if not isinstance(usage, dict):
            return {}
        result: dict[str, Any] = {}
        for index, (key, value) in enumerate(usage.items()):
            if index >= MAX_USAGE_KEYS:
                self.truncated = True
                break
            if isinstance(value, dict):
                nested = {
                    str(name): item
                    for name, item in value.items()
                    if isinstance(item, (int, float, bool)) or item is None
                }
                result[str(key)[:80]] = nested
            elif isinstance(value, (int, float, bool)) or value is None:
                result[str(key)[:80]] = value
            elif isinstance(value, str):
                result[str(key)[:80]] = self.text(value, 200)
        return result

    def response(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        result: dict[str, Any] = {}
        finish = payload.get("finish_reason", payload.get("finishReason"))
        if finish is not None:
            result["finish_reason"] = self.text(finish, 80)
        text = payload.get("text")
        if text is None:
            text = payload.get("content")
        if text is not None:
            result["text"] = self.text(text)
        reasoning = payload.get("reasoning_text")
        if reasoning is None:
            reasoning = payload.get("reasoningText")
        if reasoning is None:
            reasoning = payload.get("reasoning")
        if reasoning is not None:
            result["reasoning_text"] = self.text(reasoning)
        refusal = payload.get("refusal")
        if refusal:
            result["refusal"] = self.text(refusal)
        response_id = payload.get("response_id", payload.get("responseId"))
        if response_id:
            result["response_id"] = self.text(response_id, 240)
        model_id = payload.get("model_id", payload.get("modelId"))
        if model_id:
            result["model_id"] = self.text(model_id, 240)
        tool_calls = payload.get("tool_calls")
        if tool_calls is None:
            tool_calls = payload.get("toolCalls")
        if isinstance(tool_calls, list):
            projected = []
            if len(tool_calls) > MAX_TOOL_CALLS:
                self.truncated = True
            for call in tool_calls[:MAX_TOOL_CALLS]:
                if not isinstance(call, dict):
                    continue
                projected.append(
                    {
                        "id": self.text(call.get("id") or call.get("tool_call_id") or "", 200),
                        "name": self.text(call.get("name") or call.get("tool_name") or "", 200),
                        "arguments": self.value(
                            call.get("arguments")
                            if call.get("arguments") is not None
                            else call.get("args"),
                            limit=8_000,
                        ),
                    }
                )
            result["tool_calls"] = projected
        usage = payload.get("usage")
        if usage is not None:
            result["usage"] = self.usage(usage)
        return result


def _project_messages(projector: _Projector, messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, (list, tuple)):
        return []
    items = list(messages)
    if len(items) > MAX_RECORD_MESSAGES:
        projector.truncated = True
        head = (
            items[:1]
            if items and isinstance(items[0], dict) and items[0].get("role") == "system"
            else []
        )
        keep = MAX_RECORD_MESSAGES - len(head)
        items = [*head, *items[-keep:]]
    return [projector.message(item) for item in items]


def _shrink_record(record: dict[str, Any], projector: _Projector) -> None:
    """Deterministically bound an oversized record before it reaches disk."""
    request = record.get("request") if isinstance(record.get("request"), dict) else {}
    messages = request.get("messages") if isinstance(request.get("messages"), list) else []
    if len(messages) > 12:
        head = messages[:1] if messages and messages[0].get("role") == "system" else []
        request["messages"] = [*head, *messages[-(12 - len(head)) :]]
        request["omitted_messages"] = len(messages) - len(request["messages"])
    for message in request.get("messages", []):
        if not isinstance(message, dict):
            continue
        if isinstance(message.get("content"), str):
            message["content"] = message["content"][:1_500]
        for part in message.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"] = part["text"][:1_500]
            if isinstance(part, dict) and isinstance(part.get("output"), str):
                part["output"] = part["output"][:1_500]
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("arguments"), str):
                call["arguments"] = call["arguments"][:1_500]
    response = record.get("response") if isinstance(record.get("response"), dict) else {}
    for field in ("text", "reasoning_text", "refusal"):
        if isinstance(response.get(field), str):
            response[field] = response[field][:4_000]
    record["truncated"] = True
    projector.truncated = True


def build_record(
    *,
    request_id: str,
    run_id: str = "",
    session_id: str = "",
    attempt: int = 1,
    started_at: str = "",
    completed_at: str | None = None,
    duration_ms: int | None = None,
    model_id: str = "",
    provider_id: str = "",
    model_role: str = "",
    query_source: str = "main",
    status: str = "ok",
    messages: Any = None,
    tool_names: Any = None,
    response: Any = None,
    error: Any = None,
    status_code: int | None = None,
) -> dict[str, Any]:
    """Build one bounded, redacted record (public for tests and auxiliary calls)."""
    projector = _Projector()
    now = datetime.now(UTC).isoformat()
    recorded_messages = _project_messages(projector, messages)
    tool_items = list(tool_names or [])
    names: list[str] = []
    for item in tool_items[:MAX_TOOL_NAMES]:
        name = str(item or "")
        if name:
            names.append(projector.text(name, 200))
    if len(tool_items) > MAX_TOOL_NAMES:
        projector.truncated = True
    error_payload = None
    if isinstance(error, dict):
        error_payload = {
            key: projector.text(value, 4_000) if isinstance(value, str) else value
            for key, value in error.items()
            if key in {"category", "detail", "status", "status_code"}
        }
        if status_code is not None and "status_code" not in error_payload:
            error_payload["status_code"] = status_code
    record: dict[str, Any] = {
        "type": RECORD_TYPE,
        "schema_version": SCHEMA_VERSION,
        "request_id": projector.text(request_id, 200),
        "run_id": projector.text(run_id, 200),
        "session_id": projector.text(session_id, 200),
        "attempt": max(1, int(attempt or 1)),
        "started_at": projector.text(started_at or now, 80),
        "completed_at": projector.text(completed_at or now, 80),
        "duration_ms": max(0, int(duration_ms)) if duration_ms is not None else None,
        "status": projector.text(status, 40),
        "query_source": normalize_query_source(query_source),
        "model": {
            "model_id": projector.text(model_id, 240),
            "provider_id": projector.text(provider_id, 240),
            "role": projector.text(model_role, 80),
        },
        "request": {
            "messages": recorded_messages,
            "message_count": len(messages) if isinstance(messages, (list, tuple)) else 0,
            "tool_names": names,
        },
        "response": projector.response(response),
        "error": error_payload,
        "truncated": projector.truncated,
    }
    payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > MAX_RECORD_BYTES:
        _shrink_record(record, projector)
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > MAX_RECORD_BYTES:
        # Last resort: keep the envelope, drop the bulk.
        record["request"]["messages"] = record["request"]["messages"][-2:]
        record["request"]["omitted_messages"] = record["request"].get("omitted_messages") or "…"
        if isinstance(record.get("response"), dict):
            record["response"].pop("text", None)
            record["response"].pop("reasoning_text", None)
        record["truncated"] = True
    return record


_SOURCE_ALIASES = {
    "main": "main",
    "main_turn": "main",
    "conversation": "main",
    "foreground": "main",
    "cli": "main",
    "desktop": "main",
    "web": "main",
    "title": "session_title",
    "title_generation": "session_title",
    "session_title": "session_title",
    "compact": "compact",
    "compaction": "compact",
    "prompt_enhance": "prompt_enhance",
    "prompt-enhance": "prompt_enhance",
    "goal": "target_completion",
    "goal_check": "target_completion",
    "target_completion": "target_completion",
    "subagent": "subagent",
    "worker": "subagent",
    "sidecar": "sidecar",
    "memory_library": "sidecar",
    "moa": "sidecar",
    "planning": "sidecar",
    "workflow_planner": "sidecar",
    "unknown": "unknown",
}


def normalize_query_source(value: Any) -> str:
    """Map an internal purpose/source spelling onto the UI's fixed labels."""
    key = str(value or "").strip().lower().replace(" ", "_")
    return _SOURCE_ALIASES.get(key, "unknown" if not key else "sidecar")


def infer_query_source(
    messages: Any,
    *,
    retry_source: str = "",
    purpose: str = "",
    explicit: str = "",
) -> str:
    """Best-effort source label for ``complete_stream`` attempts.

    Title and compaction prompts are recognizable from the request itself; the
    kernel's ``retry_source`` distinguishes subagent/worker runs. An explicit
    value always wins.
    """
    if explicit:
        return normalize_query_source(explicit)
    if purpose:
        normalized = normalize_query_source(purpose)
        # ``conversation`` is the generic route purpose for every kernel call;
        # it must not mask the title/compaction heuristics below.
        if normalized not in {"main", "unknown"}:
            return normalized
    first_system = ""
    last_user = ""
    if isinstance(messages, (list, tuple)):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            content = message.get("content")
            if not isinstance(content, str):
                if isinstance(content, (list, tuple)):
                    content = " ".join(
                        str(part.get("text") or "") for part in content if isinstance(part, dict)
                    )
                else:
                    content = ""
            if role == "system" and not first_system:
                first_system = content
            if role == "user":
                last_user = content
    lowered = f"{first_system}\n{last_user}".casefold()
    if (
        "generate a concise title" in lowered
        or "concise title for this coding session" in lowered
        or "generate a short title" in lowered
    ):
        return "session_title"
    if (
        "create a precise continuation summary" in lowered
        or "summarize this conversation so the same task" in lowered
        or "create a concise chinese handoff summary" in lowered
        or "context compaction" in lowered
    ):
        return "compact"
    if str(retry_source or "").casefold() in {"subagent", "worker"}:
        return "subagent"
    return "main"


def _rotate_locked(path: Path) -> None:
    if not path.exists() or path.stat().st_size < MAX_FILE_BYTES:
        return
    try:
        oldest = path.with_name(f"model-io.{MAX_FILES - 1}.jsonl")
        if oldest.exists():
            oldest.unlink()
        for index in range(MAX_FILES - 2, 0, -1):
            source = path.with_name(f"model-io.{index}.jsonl")
            if source.exists():
                source.replace(path.with_name(f"model-io.{index + 1}.jsonl"))
        path.replace(path.with_name("model-io.1.jsonl"))
    except OSError:
        # A failed rotation must not lose the write: keep appending to the
        # active file (it is still capped by retention pruning).
        pass


def _prune_old_locked(now: float) -> None:
    global _LAST_PRUNE
    if now - _LAST_PRUNE < 3600:
        return
    _LAST_PRUNE = now
    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    try:
        for candidate in model_io_dir().glob("model-io*.jsonl"):
            try:
                mtime = datetime.fromtimestamp(candidate.stat().st_mtime, UTC)
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    candidate.unlink()
                except OSError:
                    continue
    except OSError:
        pass


def record_model_io(**kwargs: Any) -> bool:
    """Append one record if capture is enabled. Never raises to the caller."""
    try:
        if not is_enabled():
            return False
        record = build_record(**kwargs)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        if len(line.encode("utf-8")) > MAX_RECORD_BYTES + 1024:
            # The per-record cap is a hard guarantee, not an aspiration.
            return False
        directory = model_io_dir()
        with _LOCK:
            directory.mkdir(parents=True, exist_ok=True)
            path = _active_path()
            _rotate_locked(path)
            _prune_old_locked(time.time())
            try:
                with path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(line)
            except OSError:
                return False
        return True
    except Exception:  # noqa: BLE001 - diagnostics must never break a model call
        return False


def _record_files() -> list[Path]:
    try:
        files = [path for path in model_io_dir().glob("model-io*.jsonl") if path.is_file()]
    except OSError:
        return []
    files.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    return files[:MAX_SCAN_FILES]


def _tail_text(path: Path, limit: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(size - limit)
            raw = stream.read(limit)
    except OSError:
        return "", False
    text = raw.decode("utf-8", errors="replace")
    truncated = size > limit
    if truncated:
        # Drop the first partial line so parsing never sees a broken JSON object.
        newline = text.find("\n")
        text = text[newline + 1 :] if newline >= 0 else ""
    return text, truncated


def _read_records() -> tuple[list[dict[str, Any]], list[str], bool]:
    records: list[dict[str, Any]] = []
    files = _record_files()
    remaining = MAX_SCAN_BYTES
    truncated = False
    for path in files:
        if remaining <= 0:
            truncated = True
            break
        text, cut = _tail_text(path, min(remaining, MAX_FILE_BYTES))
        remaining -= len(text.encode("utf-8"))
        truncated = truncated or cut
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                truncated = True
                continue
            if isinstance(record, dict) and record.get("type") == RECORD_TYPE:
                records.append(record)
    records.sort(
        key=lambda row: (
            str(row.get("started_at") or ""),
            str(row.get("request_id") or ""),
            int(row.get("attempt") or 0),
        )
    )
    return records, [path.name for path in files], truncated


def _searchable_texts(record: dict[str, Any]) -> Iterator[tuple[str, str]]:
    request = record.get("request") if isinstance(record.get("request"), dict) else {}
    messages = request.get("messages") if isinstance(request.get("messages"), list) else []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        base = f"request.messages[{index}]"
        if isinstance(message.get("content"), str):
            yield f"{base}.content", message["content"]
        for part_index, part in enumerate(message.get("parts") or []):
            if not isinstance(part, dict):
                continue
            for field in ("text", "output", "input"):
                value = part.get(field)
                if isinstance(value, str):
                    yield f"{base}.parts[{part_index}].{field}", value
            if isinstance(part.get("input"), dict):
                yield (
                    f"{base}.parts[{part_index}].input",
                    json.dumps(part["input"], ensure_ascii=False),
                )
        for call_index, call in enumerate(message.get("tool_calls") or []):
            if isinstance(call, dict) and isinstance(call.get("arguments"), str):
                yield f"{base}.tool_calls[{call_index}].arguments", call["arguments"]
    response = record.get("response") if isinstance(record.get("response"), dict) else {}
    for field in ("text", "reasoning_text", "refusal"):
        if isinstance(response.get(field), str):
            yield f"response.{field}", response[field]
    for index, call in enumerate(response.get("tool_calls") or []):
        if isinstance(call, dict) and isinstance(call.get("arguments"), str):
            yield f"response.tool_calls[{index}].arguments", call["arguments"]
    error = record.get("error") if isinstance(record.get("error"), dict) else {}
    if isinstance(error.get("detail"), str):
        yield "error.detail", error["detail"]


def _record_matches(record: dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    lowered = needle.casefold()
    return any(lowered in text.casefold() for _, text in _searchable_texts(record))


def _snippets(record: dict[str, Any], needle: str) -> list[dict[str, str]]:
    if not needle:
        return []
    lowered = needle.casefold()
    result: list[dict[str, str]] = []
    for path, text in _searchable_texts(record):
        index = text.casefold().find(lowered)
        if index < 0:
            continue
        start = max(0, index - SEARCH_SNIPPET_CHARS // 3)
        end = min(len(text), index + len(needle) + SEARCH_SNIPPET_CHARS)
        excerpt = text[start:end].replace("\n", " ")
        result.append({"path": path, "text": excerpt})
        if len(result) >= MAX_SEARCH_SNIPPETS:
            break
    return result


def _preview(record: dict[str, Any], needle: str = "") -> dict[str, Any]:
    """Preview payload for lists: full metadata, clipped body, search snippets."""
    preview = json.loads(json.dumps(record, ensure_ascii=False))
    request = preview.setdefault("request", {})
    for message in request.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if isinstance(message.get("content"), str):
            message["content"] = _clip(message["content"], MAX_PREVIEW_CHARS)
        for part in message.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"] = _clip(part["text"], MAX_PREVIEW_CHARS)
            if isinstance(part, dict) and isinstance(part.get("output"), str):
                part["output"] = _clip(part["output"], MAX_PREVIEW_CHARS)
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("arguments"), str):
                call["arguments"] = _clip(call["arguments"], 1_000)
    response = preview.get("response") if isinstance(preview.get("response"), dict) else None
    if response:
        for field in ("text", "reasoning_text", "refusal"):
            if isinstance(response.get(field), str):
                response[field] = _clip(response[field], MAX_PREVIEW_CHARS)
        for call in response.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("arguments"), str):
                call["arguments"] = _clip(call["arguments"], 1_000)
    preview["snippets"] = _snippets(record, needle)
    preview["preview"] = True
    return preview


def list_model_io(
    query: str = "",
    limit: int = DEFAULT_LIST_LIMIT,
    run_id: str = "",
    source: str = "",
) -> dict[str, Any]:
    """Search bounded records newest-last; returns previews sorted chronologically."""
    needle = str(query or "").strip()[:200]
    run_filter = str(run_id or "").strip()[:200]
    source_filter = normalize_query_source(source) if str(source or "").strip() else ""
    try:
        requested = int(limit)
    except (TypeError, ValueError):
        requested = DEFAULT_LIST_LIMIT
    limit = max(1, min(MAX_LIST_LIMIT, requested))
    records, files, truncated = _read_records()
    matched: list[dict[str, Any]] = []
    for record in records:
        if run_filter and str(record.get("run_id") or "") != run_filter:
            continue
        if source_filter and str(record.get("query_source") or "") != source_filter:
            continue
        if not _record_matches(record, needle):
            continue
        matched.append(record)
    selected = matched[-limit:]
    return {
        "records": [_preview(record, needle) for record in selected],
        "count": len(selected),
        "total": len(matched),
        "truncated": truncated or len(matched) > len(selected),
        "source_files": files,
        "directory": str(model_io_dir()),
        "enabled": is_enabled(),
        "query": needle,
        "run_id": run_filter,
        "source": source_filter or None,
        "limits": {
            "max_file_bytes": MAX_FILE_BYTES,
            "max_files": MAX_FILES,
            "max_record_bytes": MAX_RECORD_BYTES,
            "retention_days": RETENTION_DAYS,
            "limit": limit,
        },
        "local_only": True,
        "secrets_included": False,
    }


def get_model_io_record(request_id: str) -> dict[str, Any] | None:
    """Full bounded record for one ``request_id`` (attempt ids are unique)."""
    target = str(request_id or "").strip()
    if not target:
        return None
    records, _files, _truncated = _read_records()
    for record in reversed(records):
        if str(record.get("request_id") or "") == target:
            return record
    return None


def model_io_stats() -> dict[str, Any]:
    """Tiny storage summary for the settings endpoint."""
    files = _record_files()
    total_bytes = 0
    for path in files:
        try:
            total_bytes += path.stat().st_size
        except OSError:
            continue
    return {
        "directory": str(model_io_dir()),
        "files": len(files),
        "bytes": total_bytes,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_files": MAX_FILES,
        "retention_days": RETENTION_DAYS,
    }


__all__ = [
    "DEFAULT_LIST_LIMIT",
    "MAX_FILE_BYTES",
    "MAX_FILES",
    "MAX_LIST_LIMIT",
    "MAX_RECORD_BYTES",
    "RETENTION_DAYS",
    "build_record",
    "get_model_io_record",
    "infer_query_source",
    "is_enabled",
    "list_model_io",
    "model_io_dir",
    "model_io_stats",
    "normalize_query_source",
    "record_model_io",
    "set_enabled",
    "settings_payload",
]
