"""Structured-output helpers and redacted live logs for delegated work.

The schema validation core is NOT reimplemented here: :mod:`atlas.agent.
delegation_output_schema` owns coercion, contract text, JSON extraction,
validation and the bounded retry message, and this module re-exports that one
implementation. What it adds:

* :func:`schema_digest` - a stable identity for the schema stored on a
  resumable delegation record (the schema itself is not persisted);
* :func:`validate_structured_output` - validity plus the parsed value, for
  callers that need the object rather than only the verdict;
* :func:`describe_contract` - a short Chinese human-readable summary;
* :class:`RedactedLiveLog` - append-only per-task logs where every line passes
  the Atlas egress redactor (fail-closed: a redactor fault withholds the line);
* :func:`redact_result` - shape-preserving structured redaction;
* :func:`record_completion` - an optional diagnostic audit line.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from atlas.agent.delegation_output_schema import (
    append_output_contract,
    build_retry_message,
    coerce_output_schema,
    extract_json_candidate,
    validate_output,
)

logger = logging.getLogger(__name__)

__all__ = [
    "LIVE_RETENTION_DAYS",
    "WITHHELD_LINE",
    "RedactedLiveLog",
    "append_output_contract",
    "build_retry_message",
    "coerce_output_schema",
    "describe_contract",
    "extract_json_candidate",
    "redact_result",
    "record_completion",
    "schema_digest",
    "validate_output",
    "validate_structured_output",
]

LIVE_RETENTION_DAYS = 7
WITHHELD_LINE = "[line withheld: redaction unavailable]"
_MASK = "***"
_SEGMENT = re.compile(r"[^A-Za-z0-9_-]")
_MAX_LINE_LIMIT = 600


def _atlas_redact(text: str) -> str:
    """The Atlas egress scrub; imported here so an import fault is caught by the caller."""
    from atlas.security.redaction import redact_for_egress

    return redact_for_egress(text)


def schema_digest(schema: Any) -> str:
    """``sha256:<hex>`` of the canonical JSON Schema, or ``""`` for no schema.

    Canonicalization sorts keys and drops insignificant whitespace, so the same
    schema written in a different key order yields the same digest. An invalid
    schema raises ``ValueError`` with the coercion error.
    """
    if schema is None:
        return ""
    schema_obj, error = coerce_output_schema(schema)
    if error:
        raise ValueError(error)
    canonical = json.dumps(
        schema_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_structured_output(
    text: Any, schema: Any
) -> tuple[bool, list[str], Any | None]:
    """``(ok, diagnostics<=10, parsed|None)`` for one final answer against *schema*.

    Reuses :func:`atlas.agent.delegation_output_schema.validate_output` (and its
    ``extract_json_candidate`` grammar) for the verdict and diagnostics, then
    parses the same candidate for callers that need the value. An invalid schema
    is reported as a diagnostic instead of raising.
    """
    schema_obj, error = coerce_output_schema(schema)
    if error:
        return False, [error], None
    if schema_obj is None:
        return False, ["output_schema 不能为空。"], None
    ok, diagnostics = validate_output(str(text or ""), schema_obj)
    diagnostics = list(diagnostics)[:10]
    if not ok:
        return False, diagnostics, None
    candidate = extract_json_candidate(str(text or ""))
    try:
        parsed = json.loads(candidate)
    except (ValueError, TypeError) as exc:
        return False, [f"回复不是有效 JSON：{exc}"], None
    return True, [], parsed


def describe_contract(schema: Any) -> str:
    """A short Chinese rendering of the output contract for prompts/diagnostics."""
    schema_obj, error = coerce_output_schema(schema)
    if error:
        raise ValueError(error)
    if schema_obj is None:
        raise ValueError("output_schema 不能为空。")
    schema_type = schema_obj.get("type") or "任意 JSON"
    properties = schema_obj.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = [str(item) for item in (schema_obj.get("required") or [])]
    lines = [
        "结构化输出契约：最终回复必须是符合该 JSON Schema 的 JSON 值"
        f"（类型：{schema_type}）。"
    ]
    if required:
        lines.append("必需字段：" + "、".join(required) + "。")
    if properties:
        fields = "、".join(
            f"{name}{'（必需）' if name in required else ''}" for name in properties
        )
        lines.append("字段：" + fields + "。")
    if schema_obj.get("additionalProperties") is False:
        lines.append("不允许额外字段。")
    else:
        lines.append("允许额外字段。")
    lines.append(
        "把契约追加到子任务上下文用 append_output_contract()；校验最终回复用 "
        "validate_structured_output()；校验失败时只允许一次修正轮次（build_retry_message()）。"
    )
    return "\n".join(lines)


def default_live_root() -> Path:
    """``<DATA_ROOT>/cache/delegation/live`` resolved lazily so tests isolate it."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "cache" / "delegation" / "live"


def _safe_segment(value: Any, *, fallback: str = "delegation") -> str:
    cleaned = _SEGMENT.sub("_", str(value or "")).strip("_")
    return cleaned[:80] or fallback


class RedactedLiveLog:
    """Append-only, tail-able transcript for one delegated task.

    Every line is single-line, truncated, and scrubbed through
    :func:`atlas.security.redaction.redact_for_egress` (a forced egress
    boundary). If the redactor cannot be imported or raises, the line is
    replaced with :data:`WITHHELD_LINE`; raw text is never written. I/O faults
    disable later writes instead of reaching the agent loop.
    """

    def __init__(
        self,
        delegation_id: str,
        task_index: int = 0,
        root: str | Path | None = None,
        *,
        goal: str | None = None,
        redactor: Callable[[str], str] | None = None,
    ) -> None:
        self.delegation_id = _safe_segment(delegation_id)
        try:
            self.task_index = max(0, int(task_index))
        except (TypeError, ValueError):
            raise ValueError("task_index 必须是非负整数。") from None
        self.root = Path(root) if root is not None else default_live_root()
        self.path = self.root / self.delegation_id / f"task-{self.task_index}.log"
        self._redactor = redactor or _atlas_redact
        self._lock = threading.Lock()
        self._ok = True
        self._write_header(goal)

    # -- redaction / formatting ------------------------------------------------
    def _redact(self, text: Any) -> str:
        raw = str(text if text is not None else "")
        if not raw:
            return ""
        try:
            redacted = self._redactor(raw)
        except Exception:  # noqa: BLE001 - fail closed: never fall back to raw text
            return WITHHELD_LINE
        if not isinstance(redacted, str):
            return WITHHELD_LINE
        return redacted

    def _one_line(self, text: str, limit: int) -> str:
        collapsed = " ".join(str(text or "").split())
        if len(collapsed) > limit:
            collapsed = (
                collapsed[:limit] + f" …(+{len(collapsed) - limit} chars)"
            )
        return collapsed

    def _format_line(self, role: str, text: str, limit: int) -> str:
        safe_role = self._one_line(self._redact(role), 24) or "log"
        safe_text = self._one_line(self._redact(text), limit)
        return f"{time.strftime('%H:%M:%S')} {safe_role:<9}| {safe_text}\n"

    # -- lifecycle -------------------------------------------------------------
    def _write_header(self, goal: str | None) -> None:
        if self.path.exists():
            return
        goal_line = self._one_line(self._redact(goal), 500) if goal else ""
        header = (
            "=== Atlas delegated subagent live transcript ===\n"
            f"delegation: {self.delegation_id}   task: {self.task_index}\n"
            + (f"goal: {goal_line}\n" if goal_line else "")
            + f"started: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            "(append-only; every line is credential-redacted; tail -f me)\n"
            + "=" * 40
            + "\n"
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(header)
                handle.flush()
        except OSError as exc:  # best-effort: a log must not break the run
            self._ok = False
            logger.debug("live log header failed (%s): %s", self.path, exc)

    def write(self, role: str, text: Any, limit: int = _MAX_LINE_LIMIT) -> bool:
        """Append one ``HH:MM:SS role | text`` line; ``False`` when it was dropped."""
        if not self._ok:
            return False
        try:
            line_limit = max(1, int(limit))
        except (TypeError, ValueError):
            line_limit = _MAX_LINE_LIMIT
        line = self._format_line(
            str(role or "log"),
            str(text if text is not None else ""),
            line_limit,
        )
        try:
            with self._lock, open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
            return True
        except OSError as exc:
            self._ok = False
            logger.debug("live log write failed (%s): %s", self.path, exc)
            return False

    def tail(self, n: int = 50) -> str:
        """The last *n* lines (including their newlines); empty when unreadable."""
        try:
            count = max(0, int(n))
        except (TypeError, ValueError):
            count = 50
        if count == 0:
            return ""
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = text.splitlines(keepends=True)
        return "".join(lines[-count:])

    def prune(self, max_age_days: int | float = LIVE_RETENTION_DAYS) -> int:
        """Delete stale entries under *this* root only; returns how many were removed.

        Symlinks whose resolved target is outside the root are left alone, so a
        prune can never delete another profile's (or the repository's) files.
        """
        try:
            age_days = max(0.0, float(max_age_days))
        except (TypeError, ValueError):
            age_days = float(LIVE_RETENTION_DAYS)
        root = self.root.resolve()
        if not root.is_dir():
            return 0
        cutoff = time.time() - age_days * 86400.0
        removed = 0
        try:
            children = list(root.iterdir())
        except OSError:
            return 0
        for child in children:
            try:
                resolved = child.resolve()
                if resolved != root and not resolved.is_relative_to(root):
                    continue  # a symlink escaping the live root is not ours
                if child.lstat().st_mtime >= cutoff:
                    continue
                if child.is_symlink() or child.is_file():
                    child.unlink()
                elif child.is_dir():
                    shutil.rmtree(child)
                else:
                    continue
                removed += 1
            except OSError:
                continue
        return removed


def _withheld_like(value: Any) -> Any:
    """Shape-preserving fail-closed stand-in used only if redaction is unavailable."""
    if isinstance(value, dict):
        return {key: _withheld_like(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_withheld_like(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return WITHHELD_LINE


def redact_result(result: Any, schema: Any = None) -> Any:
    """Recursively redact a delegated result while preserving its schema shape.

    ``atlas.security.redaction.redact_structured`` keeps dict keys, list lengths
    and scalar types; credential-named fields are masked outright and string
    leaves pass the egress scrub. ``schema`` is validated (when supplied) so a
    malformed contract is reported here rather than reaching a validator later;
    the redacted value keeps the original shape, not a re-serialized schema.
    """
    if schema is not None:
        _schema_obj, error = coerce_output_schema(schema)
        if error:
            raise ValueError(error)
    try:
        from atlas.security.redaction import redact_structured

        return redact_structured(result)
    except Exception:  # noqa: BLE001 - fail closed: redaction is an egress boundary
        return _withheld_like(result)


def record_completion(
    subtask_id: str,
    status: str,
    *,
    attempts: int = 0,
    error: str | None = None,
    backend: str | None = None,
    output_schema_digest: str | None = None,
    result: Any = None,
) -> bool:
    """Optionally record a delegation completion in the local maintenance audit.

    Details are redacted *before* the write; a result is summarized (bounded
    text) rather than stored whole. Audit failures are logged and reported as
    ``False``; they never fail the delegation.
    """
    try:
        summary = None
        if result is not None:
            if isinstance(result, str):
                summary = result[:600]
            else:
                summary = json.dumps(result, ensure_ascii=False, default=str)[:600]
        details = redact_result(
            {
                "subtask_id": str(subtask_id)[:128],
                "backend": backend,
                "attempts": int(attempts),
                "output_schema_digest": output_schema_digest,
                "error": str(error)[:600] if error else None,
                "result_summary": summary,
            }
        )
        from atlas.diagnostic_store import record_audit_event

        record_audit_event(
            "delegation",
            f"completion:{str(subtask_id)[:140]}",
            outcome=str(status)[:32],
            details=details if isinstance(details, dict) else {"detail": details},
        )
        return True
    except Exception:  # health: audit is best-effort, never a delegation dependency
        logger.debug("delegation completion audit failed for %s", subtask_id, exc_info=True)
        return False
