"""Low-disk prompt for the auto-prune decision (off by default).

Auto-prune deletes history, so it is opt-in. A user who never decided still deserves to
hear about it when the disk holding ``state.db`` runs low: every surface asks once the
disk is low, and the question stops forever once ``sessions.auto_prune`` is decided
(either answer). "Later" snoozes for seven days by default.

The hot-path gate is two syscalls (``os.stat`` plus ``shutil.disk_usage``,
microseconds), so it is safe to run at every session start. Only after it fires does
:func:`advise` open the database read-only to estimate what a prune would free, so the
prompt can say plainly when pruning will not fix the disk (nothing old enough to delete,
or history is a small share of the full disk).

The expensive all-rows byte total is measured once and cached under the state directory
for seven days, scaled by how much ``state.db`` has grown since. The startup path uses
only that stored estimate (:func:`cached_advice`) and never scans the store.

Configuration lives under ``runtime.prune_advisor`` in ``atlas.toml``; the session
decision reads ``sessions.auto_prune`` / ``sessions.retention_days`` from the Atlas
config when an explicit ``sessions`` mapping is not supplied.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

GIB = 1024**3
# Low = under 2 GiB free, or under 10% free while also under 20 GiB (a 10%-free 4 TB
# disk is fine; a 10%-free 100 GB disk is not).
LOW_FREE_FLOOR = 2 * GIB
LOW_FREE_PERCENT = 10.0
LOW_FREE_HEADROOM = 20 * GIB
SNOOZE_DAYS = 7.0
ESTIMATE_TTL_DAYS = 7.0
CLI_ADVICE_TTL_SECONDS = 86400.0

_SNOOZE_FILE = ".auto_prune_prompt.json"
_ESTIMATE_FILE = ".auto_prune_estimate.json"
_DECISION_FILE = ".auto_prune_decision.json"
DECISION_KEY = "sessions.auto_prune"


@dataclass(frozen=True)
class AdvisorSettings:
    enabled: bool = True
    low_free_floor_bytes: int = LOW_FREE_FLOOR
    low_free_percent: float = LOW_FREE_PERCENT
    low_free_headroom_bytes: int = LOW_FREE_HEADROOM
    snooze_days: float = SNOOZE_DAYS
    estimate_ttl_days: float = ESTIMATE_TTL_DAYS
    retention_days: int = 90
    vacuum_after_prune: bool = True


@dataclass(frozen=True)
class DiskSnapshot:
    db_bytes: int
    free_bytes: int
    total_bytes: int

    @property
    def low(self) -> bool:
        return is_low(self)


def is_low(snapshot: DiskSnapshot, settings: AdvisorSettings | None = None) -> bool:
    config = settings or AdvisorSettings()
    if snapshot.total_bytes <= 0:
        return False
    free_pct = snapshot.free_bytes * 100.0 / snapshot.total_bytes
    return snapshot.free_bytes < config.low_free_floor_bytes or (
        free_pct < config.low_free_percent
        and snapshot.free_bytes < config.low_free_headroom_bytes
    )


@dataclass(frozen=True)
class ReclaimEstimate:
    prunable_sessions: int
    total_sessions: int
    prunable_bytes: int
    total_bytes: int
    reclaim_bytes: int
    total_source: str  # "measured" | "cached"
    estimate_ok: bool = True


@dataclass(frozen=True)
class Advice:
    disk: DiskSnapshot
    retention_days: int
    prunable_sessions: int
    total_sessions: int
    reclaim_bytes: int
    estimate_ok: bool = True
    vacuum_after_prune: bool = True

    @property
    def helps(self) -> bool:
        """At least 1 GiB free, or enough to lift the disk back out of the low band."""
        if self.prunable_sessions == 0:
            return False
        lifted = DiskSnapshot(
            self.disk.db_bytes - self.reclaim_bytes,
            self.disk.free_bytes + self.reclaim_bytes,
            self.disk.total_bytes,
        )
        return self.reclaim_bytes >= GIB or not lifted.low


def _now(clock: Callable[[], float] | None, now: float | None) -> float:
    if now is not None:
        return float(now)
    return float(clock() if clock is not None else time.time())


def _runtime_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    if config is not None:
        if not isinstance(config, Mapping):
            raw = getattr(config, "raw", None)
            config = raw if isinstance(raw, Mapping) else None
        runtime = config.get("runtime", {}) if isinstance(config, Mapping) else {}
        section = runtime.get("prune_advisor", {}) if isinstance(runtime, Mapping) else {}
        return dict(section) if isinstance(section, Mapping) else {}
    try:
        from atlas.config import get_config

        runtime = get_config().get("runtime", {})
        section = runtime.get("prune_advisor", {}) if isinstance(runtime, Mapping) else {}
        return dict(section) if isinstance(section, Mapping) else {}
    except Exception:  # noqa: BLE001 - the hot gate must not depend on config import
        return {}


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _non_negative_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def settings_from_config(config: Mapping[str, Any] | None = None) -> AdvisorSettings:
    section = _runtime_settings(config)
    enabled = section.get("enabled", True)
    if not isinstance(enabled, bool):
        enabled = True
    percent = _coerce_float(section.get("low_free_percent"), LOW_FREE_PERCENT)
    return AdvisorSettings(
        enabled=enabled,
        low_free_floor_bytes=_positive_int(
            section.get("low_free_floor_bytes"), LOW_FREE_FLOOR
        ),
        low_free_percent=max(0.0, percent),
        low_free_headroom_bytes=_positive_int(
            section.get("low_free_headroom_bytes"), LOW_FREE_HEADROOM
        ),
        snooze_days=_coerce_float(section.get("snooze_days"), SNOOZE_DAYS),
        estimate_ttl_days=_coerce_float(section.get("estimate_ttl_days"), ESTIMATE_TTL_DAYS),
        retention_days=_non_negative_int(section.get("retention_days"), 90),
        vacuum_after_prune=bool(section.get("vacuum_after_prune", True)),
    )


def _sessions_config(
    config: Mapping[str, Any] | None, sessions: Mapping[str, Any] | None
) -> dict[str, Any]:
    if sessions is not None:
        return dict(sessions)
    if config is not None:
        if not isinstance(config, Mapping):
            raw = getattr(config, "raw", None)
            config = raw if isinstance(raw, Mapping) else None
        node = config.get("sessions", {}) if isinstance(config, Mapping) else {}
        return dict(node) if isinstance(node, Mapping) else {}
    try:
        from atlas.config import get_config

        node = get_config().get("sessions", {})
        return dict(node) if isinstance(node, Mapping) else {}
    except Exception:  # noqa: BLE001
        return {}


def _retention_days(sessions: Mapping[str, Any], settings: AdvisorSettings) -> int:
    try:
        days = int(sessions.get("retention_days", settings.retention_days))
    except (TypeError, ValueError):
        return settings.retention_days
    return days if days >= 0 else settings.retention_days


def _state_dir(state_dir: Path | str | None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    try:
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT)
    except Exception:  # noqa: BLE001 - config import is optional for the sidecars
        return Path.cwd()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: Mapping[str, Any]) -> bool:
    """Atomic sidecar write; a full disk that cannot take it just means the next run re-asks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        temporary.write_text(json.dumps(dict(data), ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
        return True
    except OSError as exc:
        logger.debug("auto-prune sidecar not written: %s", exc)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def disk_snapshot(
    db_path: Path | str,
    data_root: Path | str,
    *,
    stat_fn: Callable[[Any], Any] = os.stat,
    usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> DiskSnapshot | None:
    """``state.db`` size plus free/total bytes of the data filesystem; two syscalls."""
    try:
        size = int(stat_fn(db_path).st_size)
        usage = usage_fn(data_root)
    except OSError:
        return None
    return DiskSnapshot(size, int(usage.free), int(usage.total))


def decision(
    *,
    state_dir: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    sessions: Mapping[str, Any] | None = None,
) -> bool | None:
    """The settled answer (``True``/``False``), or ``None`` while still undecided."""
    raw = _sessions_config(config, sessions).get("auto_prune")
    if raw is not None:
        return bool(raw)
    stored = _read_json(_state_dir(state_dir) / _DECISION_FILE)
    if DECISION_KEY in stored:
        return bool(stored[DECISION_KEY])
    return None


def decide(
    enable: bool,
    *,
    state_dir: Path | str | None = None,
    decision_now: float | None = None,
) -> bool:
    """Persist the user's answer; ends the prompt for good and clears any snooze."""
    path = _state_dir(state_dir)
    ok = _write_json(
        path / _DECISION_FILE,
        {DECISION_KEY: bool(enable), "decided_at": float(decision_now or time.time())},
    )
    if ok:
        try:
            (path / _SNOOZE_FILE).unlink(missing_ok=True)
        except OSError:
            pass
    return ok


def snoozed(
    *, state_dir: Path | str | None = None, now: float | None = None,
    clock: Callable[[], float] | None = None,
) -> bool:
    stored = _read_json(_state_dir(state_dir) / _SNOOZE_FILE)
    try:
        until = float(stored.get("snoozed_until", 0))
    except (TypeError, ValueError):
        return False
    return _now(clock, now) < until


def snooze(
    *,
    state_dir: Path | str | None = None,
    days: float | None = None,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    settings: AdvisorSettings | None = None,
) -> bool:
    length = (settings or AdvisorSettings()).snooze_days if days is None else float(days)
    return _write_json(
        _state_dir(state_dir) / _SNOOZE_FILE,
        {"snoozed_until": _now(clock, now) + length * 86400.0},
    )


def should_ask(
    db_path: Path | str,
    data_root: Path | str,
    *,
    state_dir: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    sessions: Mapping[str, Any] | None = None,
    settings: AdvisorSettings | None = None,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    stat_fn: Callable[[Any], Any] = os.stat,
    usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> DiskSnapshot | None:
    """The cheap gate every surface runs: the snapshot when low and undecided/unsnoozed."""
    policy = settings or settings_from_config(config)
    if not policy.enabled:
        return None
    snapshot = disk_snapshot(db_path, data_root, stat_fn=stat_fn, usage_fn=usage_fn)
    if snapshot is None or not is_low(snapshot, policy):
        return None
    if decision(state_dir=state_dir, config=config, sessions=sessions) is not None:
        return None
    if snoozed(state_dir=state_dir, now=now, clock=clock):
        return None
    return snapshot


def _sqlite_uri(path: Path) -> str:
    resolved = path.resolve()
    return "file:" + quote(resolved.as_posix(), safe="/:") + "?mode=ro"


def _table_columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return {}
    return {str(row[1]): str(row[2] or "").upper() for row in rows}


_IDENTITY_COLUMNS = frozenset({"id", "session_id"})


def _length_sum(columns: Mapping[str, str]) -> str:
    texty = [
        name
        for name, kind in columns.items()
        if kind not in {"INTEGER", "REAL", "BLOB", "NUMERIC"}
        and name.lower() not in _IDENTITY_COLUMNS
    ]
    if not texty:
        return "0"
    parts = [f"COALESCE(LENGTH(\"{name}\"),0)" for name in texty]
    return " + ".join(parts)


def estimate_reclaimable(
    db_path: Path | str,
    *,
    ttl_days: float = ESTIMATE_TTL_DAYS,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    retention_days: int = 90,
    cache_path: Path | str | None = None,
) -> ReclaimEstimate:
    """Estimate what a prune would free, opening the store read-only.

    The all-rows byte total is reused from the sidecar cache while it is younger than
    ``ttl_days`` and scaled by how much the database grew since it was measured; the
    prunable share is always computed from the live session index.
    """
    path = Path(db_path)
    current = _now(clock, now)
    cache_file = Path(cache_path) if cache_path is not None else path.parent / _ESTIMATE_FILE
    stored = _read_json(cache_file)
    cached_total: int | None = None
    try:
        measured_at = float(stored["total_bytes_at"])
        base_bytes = int(stored["total_at_db_bytes"])
        total_bytes_cached = int(stored["total_bytes"])
    except (KeyError, TypeError, ValueError):
        pass
    else:
        fresh = current - measured_at <= float(ttl_days) * 86400.0
        if fresh and base_bytes > 0 and total_bytes_cached > 0:
            try:
                db_bytes = path.stat().st_size
            except OSError:
                db_bytes = 0
            if db_bytes > 0:
                cached_total = int(total_bytes_cached * db_bytes / base_bytes)
    source = "cached" if cached_total is not None else "measured"

    empty = ReclaimEstimate(0, 0, 0, 0, 0, source, estimate_ok=False)
    try:
        conn = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        logger.debug("auto-prune estimate: cannot open store read-only: %s", exc)
        return empty
    try:
        sessions_columns = _table_columns(conn, "sessions")
        message_columns = _table_columns(conn, "messages")
        if "ended_at" not in sessions_columns or not message_columns:
            return empty
        lens = _length_sum(message_columns)
        total_sessions = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        cutoff = current - max(0, int(retention_days)) * 86400.0
        time_column = (
            "COALESCE(last_activity_at, ended_at)"
            if "last_activity_at" in sessions_columns
            else "ended_at"
        )
        conditions = ["ended_at IS NOT NULL", f"{time_column} < ?"]
        params: list[Any] = [cutoff]
        if "pinned" in sessions_columns:
            conditions.append("COALESCE(pinned, 0) = 0")
        where = " AND ".join(conditions)
        prunable_sessions = int(
            conn.execute(f"SELECT COUNT(*) FROM sessions WHERE {where}", params).fetchone()[0]
        )
        prunable_bytes = int(
            conn.execute(
                f"SELECT COALESCE(SUM({lens}),0) FROM messages "
                f"WHERE session_id IN (SELECT id FROM sessions WHERE {where})",
                params,
            ).fetchone()[0]
        )
        if cached_total is None:
            total_bytes = int(
                conn.execute(f"SELECT COALESCE(SUM({lens}),0) FROM messages").fetchone()[0]
            )
        else:
            total_bytes = cached_total
        db_bytes = int(path.stat().st_size)
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.debug("auto-prune estimate: store unreadable: %s", exc)
        return empty
    finally:
        conn.close()

    total_bytes = max(total_bytes, prunable_bytes)
    reclaim = int(db_bytes * prunable_bytes / total_bytes) if total_bytes else 0
    reclaim = min(reclaim, db_bytes)
    estimate = ReclaimEstimate(
        prunable_sessions=prunable_sessions,
        total_sessions=total_sessions,
        prunable_bytes=prunable_bytes,
        total_bytes=total_bytes,
        reclaim_bytes=reclaim,
        total_source=source,
        estimate_ok=True,
    )
    data = _read_json(cache_file)
    if cached_total is None:
        data["total_bytes"] = total_bytes
        data["total_at_db_bytes"] = db_bytes
        data["total_bytes_at"] = current
    data["advice"] = {
        "retention_days": int(retention_days),
        "prunable": prunable_sessions,
        "total": total_sessions,
        "db_bytes": db_bytes,
        "reclaim_bytes": reclaim,
        "prunable_bytes": prunable_bytes,
        "total_bytes": total_bytes,
    }
    data["advice_at"] = current
    _write_json(cache_file, data)
    return estimate


def advise(
    db_path: Path | str,
    data_root: Path | str,
    *,
    state_dir: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    sessions: Mapping[str, Any] | None = None,
    settings: AdvisorSettings | None = None,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    stat_fn: Callable[[Any], Any] = os.stat,
    usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> Advice | None:
    """:func:`should_ask` plus the reclaim estimate; the only path that reads the store."""
    policy = settings or settings_from_config(config)
    snapshot = should_ask(
        db_path,
        data_root,
        state_dir=state_dir,
        config=config,
        sessions=sessions,
        settings=policy,
        now=now,
        clock=clock,
        stat_fn=stat_fn,
        usage_fn=usage_fn,
    )
    if snapshot is None:
        return None
    values = _sessions_config(config, sessions)
    retention = _retention_days(values, policy)
    try:
        estimate = estimate_reclaimable(
            db_path,
            ttl_days=policy.estimate_ttl_days,
            now=_now(clock, now),
            retention_days=retention,
            cache_path=(_state_dir(state_dir) / _ESTIMATE_FILE) if state_dir else None,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.debug("auto-prune advice: estimate unavailable: %s", exc)
        return Advice(
            snapshot,
            retention,
            0,
            0,
            0,
            estimate_ok=False,
            vacuum_after_prune=bool(values.get("vacuum_after_prune", policy.vacuum_after_prune)),
        )
    return Advice(
        snapshot,
        retention,
        estimate.prunable_sessions,
        estimate.total_sessions,
        estimate.reclaim_bytes,
        estimate_ok=estimate.estimate_ok,
        vacuum_after_prune=bool(values.get("vacuum_after_prune", policy.vacuum_after_prune)),
    )


def cached_advice(
    db_path: Path | str,
    data_root: Path | str,
    *,
    state_dir: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    sessions: Mapping[str, Any] | None = None,
    settings: AdvisorSettings | None = None,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    stat_fn: Callable[[Any], Any] = os.stat,
    usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> tuple[Advice | None, bool]:
    """``(advice, stale)`` from the stored estimate only: no database read at startup.

    ``(None, True)`` means nothing usable is stored; ``stale`` over the one-day advice
    TTL still answers, because refusing it would let a user who launches less often than
    the TTL miss the question forever.
    """
    policy = settings or settings_from_config(config)
    snapshot = should_ask(
        db_path,
        data_root,
        state_dir=state_dir,
        config=config,
        sessions=sessions,
        settings=policy,
        now=now,
        clock=clock,
        stat_fn=stat_fn,
        usage_fn=usage_fn,
    )
    if snapshot is None:
        return None, False
    values = _sessions_config(config, sessions)
    retention = _retention_days(values, policy)
    cache = (_state_dir(state_dir) / _ESTIMATE_FILE) if state_dir else (
        Path(db_path).parent / _ESTIMATE_FILE
    )
    stored = _read_json(cache)
    estimate = stored.get("advice")
    try:
        if not (isinstance(estimate, dict) and int(estimate["retention_days"]) == retention):
            return None, True
        stale = _now(clock, now) - float(stored["advice_at"]) > CLI_ADVICE_TTL_SECONDS
        reclaim = int(estimate["reclaim_bytes"]) * snapshot.db_bytes // max(
            int(estimate["db_bytes"]), 1
        )
        return (
            Advice(
                snapshot,
                retention,
                int(estimate["prunable"]),
                int(estimate["total"]),
                min(reclaim, snapshot.db_bytes),
                estimate_ok=True,
                vacuum_after_prune=bool(
                    values.get("vacuum_after_prune", policy.vacuum_after_prune)
                ),
            ),
            stale,
        )
    except (KeyError, TypeError, ValueError):
        return None, True


def _gb(value: int) -> str:
    return f"{value / GIB:.1f} GB" if value >= GIB else f"{max(value, 0) / 1024**2:.0f} MB"


def _sessions_label(count: int) -> str:
    return f"{count} 个会话"


def advice_lines(advice: Advice) -> list[str]:
    """Plain-text prompt shared by every surface (no markup)."""
    disk = advice.disk
    lines = [
        f"磁盘空间不足：可用 {_gb(disk.free_bytes)} / 共 {_gb(disk.total_bytes)}。"
        f"会话历史（state.db）占用 {_gb(disk.db_bytes)}。",
        f"自动清理处于关闭状态。开启后会删除超过 {advice.retention_days} 天未活动的已结束会话，"
        "每日一次（置顶和进行中的会话保留）。",
    ]
    if not advice.estimate_ok:
        lines.append("无法读取 state.db，暂时估算不出能腾出多少空间。")
    elif advice.prunable_sessions == 0:
        held = (
            f"没有任何会话超过 {advice.retention_days} 天"
            if advice.total_sessions
            else "没有可删除的会话历史"
        )
        lines.append(f"现在清理没有帮助：{held}。占用空间的是别的文件。")
    elif not advice.helps:
        lines.append(
            f"清理只能释放约 {_gb(advice.reclaim_bytes)} 的历史"
            f"（{_sessions_label(advice.prunable_sessions)}），不足以单独解决这块磁盘。"
        )
    else:
        lines.append(
            f"清理可释放约 {_gb(advice.reclaim_bytes)} 的历史"
            f"（{advice.prunable_sessions} / {_sessions_label(advice.total_sessions)}）。"
        )
    if advice.estimate_ok and advice.prunable_sessions:
        lines.append(
            "删除历史只会在 state.db 内部释放页；要把空间还给磁盘，需要在其他 Atlas "
            "窗口关闭时运行一次 VACUUM。"
        )
    lines.append(
        "将 sessions.auto_prune 设为 true 开启、设为 false 永不再问；"
        "选择“稍后”则在 7 天后再次提醒。"
    )
    return lines


__all__ = [
    "Advice",
    "AdvisorSettings",
    "CLI_ADVICE_TTL_SECONDS",
    "DECISION_KEY",
    "DiskSnapshot",
    "ESTIMATE_TTL_DAYS",
    "GIB",
    "LOW_FREE_FLOOR",
    "LOW_FREE_HEADROOM",
    "LOW_FREE_PERCENT",
    "ReclaimEstimate",
    "SNOOZE_DAYS",
    "advice_lines",
    "advise",
    "cached_advice",
    "decide",
    "decision",
    "disk_snapshot",
    "estimate_reclaimable",
    "is_low",
    "settings_from_config",
    "should_ask",
    "snooze",
    "snoozed",
]
