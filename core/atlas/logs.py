"""Backend logging and compact per-run diagnostic events."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

import structlog

from atlas.config import DATA_ROOT, AtlasConfig, get_config

LOG_DIR = DATA_ROOT / "data" / "logs"
#: A CLI log may grow to this size before the next CLI start rotates it.
CLI_LOG_MAX_BYTES = 32 * 1024 * 1024
_configure_lock = threading.Lock()
_cli_configure_lock = threading.Lock()
_cli_configured = False
_event_lock = threading.Lock()
_run_paths: dict[str, Path] = {}
_SENSITIVE_KEYS = {"api_key", "apikey", "authorization", "password", "secret", "token",
                   "access_token", "refresh_token", "credentials"}
_SECRET_TEXT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_TEXT = re.compile(r"(?i)\bBearer\s+[^\s,;]+")


def _trace_context(
    _logger: Any, _method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Stamp the active OTel trace/span id onto the record.

    Lazy import keeps ``atlas.logs`` free of the OpenTelemetry dependency when
    telemetry is not configured, and keeps a broken import from costing logs.
    """
    try:
        from atlas.telemetry import current_ids

        ids = current_ids()
    except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError):
        return event_dict
    if ids:
        event_dict.update(ids)
    return event_dict


def _request_context(
    _logger: Any, _method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Stamp the access middleware's correlation id onto every record.

    This is what ties an HTTP/WS access line to the warnings and errors the
    request produced, and what lets a renderer log line (which posts its own
    correlation id) be joined with the backend's view of the same operation.
    """
    try:
        from atlas.api.access_log import current_request_id

        request_id = current_request_id()
    except (ImportError, AttributeError, ValueError, TypeError):
        request_id = ""
    if request_id:
        event_dict.setdefault("request_id", request_id)
    return event_dict


def configure_logging(config: AtlasConfig | None = None) -> Path:
    """Install Atlas handlers once; JSON on disk, configured format on stderr."""
    config = config or get_config()
    level = getattr(logging, config.log_level, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "backend.log"
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _trace_context,
        _request_context,
    ]
    with _configure_lock:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_atlas_runtime_handler", False):
                root.removeHandler(handler)
                handler.close()
        file_handler = TimedRotatingFileHandler(
            log_path, when="midnight", backupCount=14, encoding="utf-8", utc=True,
        )
        console_handler = logging.StreamHandler(sys.stderr)
        renderers = (
            structlog.processors.JSONRenderer(ensure_ascii=False),
            structlog.processors.JSONRenderer(ensure_ascii=False)
            if config.log_format.lower() == "json"
            else structlog.dev.ConsoleRenderer(colors=False),
        )
        for handler, renderer in zip((file_handler, console_handler), renderers):
            handler._atlas_runtime_handler = True  # type: ignore[attr-defined]
            handler.setLevel(level)
            handler.setFormatter(structlog.stdlib.ProcessorFormatter(
                foreign_pre_chain=processors,
                processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
            ))
            root.addHandler(handler)
        root.setLevel(level)
        structlog.configure(
            processors=[structlog.stdlib.filter_by_level, *processors,
                        structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
            logger_factory=structlog.stdlib.LoggerFactory(),
            wrapper_class=structlog.stdlib.BoundLogger,
            cache_logger_on_first_use=False,
        )
        access_log = logging.getLogger("uvicorn.access")
        access_log.setLevel(logging.WARNING)
    return log_path


def _summary(value: Any, key: str = "") -> Any:
    normalized = key.lower().replace("-", "_")
    if normalized in _SENSITIVE_KEYS or normalized.endswith(("_api_key", "_secret", "_password")):
        return "[redacted]"
    if normalized in {"output", "stdout", "stderr", "content", "prompt", "arguments"}:
        return {"length": len(value) if isinstance(value, (str, bytes, list, dict)) else 0}
    if isinstance(value, dict):
        return {str(k): _summary(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_summary(item) for item in value[:20]]
    if isinstance(value, str):
        value = _SECRET_TEXT.sub(r"\1\2[redacted]", value)
        value = _BEARER_TEXT.sub("Bearer [redacted]", value)
        return value[:1000] + ("…" if len(value) > 1000 else "")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _summary(str(value))


def append_run_event(run_id: str, event: str, **fields: Any) -> Path:
    """Append one event and return its file path; fields are metadata/summaries only.

    The first event fixes the run's date directory, including runs crossing midnight.
    Full output/prompt/arguments fields become lengths; secret fields are redacted.
    Callers must avoid embedding credentials in free-form summaries.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("run_id must contain only letters, digits, underscores or hyphens")
    now = datetime.now(timezone.utc)
    record = {
        **_summary(fields),
        "timestamp": now.isoformat(),
        "event": event,
        "run_id": run_id,
    }
    with _event_lock:
        event_path = _run_paths.setdefault(run_id, LOG_DIR / "runs" / now.strftime("%Y-%m-%d") / f"{run_id}.jsonl")
        event_path.parent.mkdir(parents=True, exist_ok=True)
        with event_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        if event == "run_end":
            _run_paths.pop(run_id, None)
    return event_path


def _log_dir() -> Path:
    """Resolve the log directory at call time so a swapped DATA_ROOT applies."""
    from atlas import config as atlas_config

    return Path(atlas_config.DATA_ROOT) / "data" / "logs"


def configure_cli_logging(config: AtlasConfig | None = None) -> Path:
    """Give the CLI a durable JSONL sink next to the backend's log.

    ``atlas.cli`` writes machine-readable data on stdout, so both sinks here
    use stderr + ``data/logs/cli.log`` only. The file is checked for the 32 MiB
    cap before the handler opens it; oversized files are zstd-archived by
    :mod:`atlas.log_rotation`, then midnight rotation and the 14-file backend
    retention policy keep the directory bounded. Idempotent: repeated calls
    replace only this function's handlers.
    """
    global _cli_configured
    config = config or get_config()
    level = getattr(logging, config.log_level, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    directory = _log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "cli.log"
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _trace_context,
        _request_context,
    ]
    with _cli_configure_lock:
        if _cli_configured:
            return log_path
        try:
            from atlas.log_rotation import rotate_log

            rotate_log(log_path, max_bytes=CLI_LOG_MAX_BYTES)
        except (ImportError, OSError, ValueError, TypeError, RuntimeError):
            pass
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_atlas_cli_handler", False):
                root.removeHandler(handler)
                handler.close()
        file_handler = TimedRotatingFileHandler(
            log_path, when="midnight", backupCount=14, encoding="utf-8", utc=True,
        )
        console_handler = logging.StreamHandler(sys.stderr)
        json_mode = str(getattr(config, "log_format", "") or "").lower() == "json"
        renderers = (
            structlog.processors.JSONRenderer(ensure_ascii=False),
            structlog.processors.JSONRenderer(ensure_ascii=False)
            if json_mode else structlog.dev.ConsoleRenderer(colors=False),
        )
        for handler, renderer in zip((file_handler, console_handler), renderers):
            handler._atlas_cli_handler = True  # type: ignore[attr-defined]
            handler.setLevel(level)
            handler.setFormatter(structlog.stdlib.ProcessorFormatter(
                foreign_pre_chain=processors,
                processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
            ))
            root.addHandler(handler)
        if root.level > level or root.level == logging.NOTSET:
            root.setLevel(level)
        structlog.configure(
            processors=[structlog.stdlib.filter_by_level, *processors,
                        structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
            logger_factory=structlog.stdlib.LoggerFactory(),
            wrapper_class=structlog.stdlib.BoundLogger,
            cache_logger_on_first_use=False,
        )
        # One correlation id per CLI invocation; child loggers inherit it.
        structlog.contextvars.bind_contextvars(
            process="cli", correlation_id=f"cli-{uuid.uuid4().hex[:12]}",
        )
        _cli_configured = True
    return log_path


__all__ = [
    "CLI_LOG_MAX_BYTES",
    "LOG_DIR",
    "append_run_event",
    "configure_cli_logging",
    "configure_logging",
]
