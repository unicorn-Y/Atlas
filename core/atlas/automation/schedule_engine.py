"""ScheduleEngine — durable timed drive for Atlas (Wave 6 / W6-4).

This is a second, independent scheduler next to the DBOS-backed
:class:`atlas.automation.engine.AutomationEngine`.  It is deliberately named
``ScheduleEngine`` so the two cannot be confused in imports or introspection.

Responsibilities
----------------
* Recurrence rules: 5/6/7-field cron (``croniter``), RFC 5545 ``RRULE``
  (``dateutil.rrule``) expressed as a cron-family trigger, fixed intervals and
  absolute one-shot instants.  Every rule is evaluated as a *wall clock* in an
  explicit IANA timezone via ``zoneinfo``.  A DST spring-forward gap skips the
  nonexistent local time; a fall-back overlap fires only at the earlier
  instant.  This mirrors the reference schedule package's
  "gaps skip a date and overlaps use the earlier instant".
* Persistence: one JSON document written through
  :func:`atlas.atomic_io.atomic_write_text`; the store re-reads before every
  mutation under a cross-process advisory lock
  (:mod:`atlas.automation.file_lock`), so two workers cannot lose each other's
  state and a failed write never leaves uncommitted state in memory.
* Dispatch policy (Wave 8): every delivery goes through :meth:`dispatch`.
  ``tick`` (timed) and the facade's ``run_now`` (forced due occurrence through
  the same tick) share it, and a goal row is routed to
  :class:`atlas.automation.goal_judge.GoalCycleRunner` (execute → judge →
  continue) instead of a single plain turn.  :meth:`run_goal_cycle` exposes the
  same goal cycle to the legacy ``run_drive`` call path without touching
  schedule state.
* Misfire policy: on the first tick after downtime, missed windows are handled
  by ``skip``, ``fire_once`` (latest missed window) or bounded ``catch_up``
  (latest N windows, dispatched oldest-first).  ``next_run_at`` is reserved
  *before* dispatch, so a crash or a second ticker cannot replay the same
  occurrence.
* Beyond the reference: ``skip_if_running`` reentry lock, exponential bounded
  failure backoff with ``retry_pending``, per-task delivery history and a
  global management audit log.

The module has no import-time side effects and does not import
:mod:`atlas.scheduler`; ``public_task_view`` returns the exact dict shape that
``atlas.scheduler.ScheduledTask.from_dict`` accepts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from atlas.automation.goal_judge import (
    goal_session_id,
    is_goal_action,
)
from atlas.automation.schedule_store import (
    ID_PATTERN,
    MAX_AUDIT_LIMIT,
    MAX_HISTORY_LIMIT,
    MISFIRE_POLICIES,
    TASK_STATUSES,
    TRIGGER_TYPES,
    ScheduleStateError,
    ScheduleStore,
    iso,
    normalize_schedule_record,
    public_task_view,
)

log = logging.getLogger(__name__)

MAX_RULE_SCAN = 10_000
DEFAULT_HISTORY_LIMIT = 200
DEFAULT_AUDIT_LIMIT = 500
DEFAULT_FAILURE_BACKOFF_BASE_SECONDS = 30.0
DEFAULT_FAILURE_BACKOFF_FACTOR = 2.0
DEFAULT_FAILURE_BACKOFF_MAX_SECONDS = 3600.0
DEFAULT_MISFIRE_GRACE_SECONDS = 60.0
DEFAULT_MAX_CATCH_UP = 5
MAX_MAX_CATCH_UP = 100

RRULE_EXPRESSION_KEYS = ("rrule", "recurrence")
CRON_EXPRESSION_KEYS = ("expression", "cron", "cron_expr", "expr")
TIMEZONE_KEYS = ("timezone", "tz", "time_zone", "timeZone")
DATE_VALUE_KEYS = ("at", "run_time", "run_date", "date")

_CRON_FIELDS = ("second", "minute", "hour", "day", "month", "day_of_week")
_WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_UNTIL_PATTERN = re.compile(r"(?i)(UNTIL=)([^;]+)")
_RRULE_LINES = re.compile(r"(?im)^\s*(DTSTART|RRULE)\b")
_MAX_ERROR_CHARS = 500


class ScheduleError(RuntimeError):
    """Base class for schedule engine failures."""


class ScheduleValidationError(ScheduleError, ValueError):
    """A trigger, field or state value violates the schedule contract."""


class ScheduleConflictError(ScheduleValidationError):
    """The requested id already exists or the task is in a conflicting state."""


class ScheduleNotFoundError(ScheduleError):
    """The requested task id is not present in the store."""


class ScheduleRuntimeError(ScheduleError):
    """The engine is not wired for an operation (for example, no dispatch)."""


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _local_wall(value: datetime, tz: ZoneInfo) -> datetime:
    return _as_utc(value).astimezone(tz).replace(tzinfo=None)


def _enum_text(value: Any) -> str:
    """String/enum normalizer: legacy ``TaskStatus.ACTIVE`` -> ``"active"``."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _load_zone(name: str, *, field_name: str = "timezone") -> ZoneInfo:
    candidate = str(name or "").strip()
    if not candidate:
        raise ScheduleValidationError(f"{field_name} 不能为空")
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleValidationError(f"{field_name} 不是有效的 IANA 时区: {candidate!r}") from exc


def _resolve_local_wall(naive: datetime, tz: ZoneInfo) -> datetime | None:
    """Resolve a naive wall clock in *tz*.

    ``fold=0`` makes a fall-back overlap resolve to the earlier instant.  A
    wall clock that does not round-trip is a spring-forward gap and returns
    ``None`` so recurring rules can skip that date; one-shot instants reject it.
    """
    aware = naive.replace(tzinfo=tz)
    roundtrip = aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    if roundtrip != naive:
        return None
    return aware.astimezone(UTC)


def _parse_iso_datetime(value: Any, *, field_name: str = "datetime") -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        raise ScheduleValidationError(f"{field_name} 不能为空")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ScheduleValidationError(f"{field_name} 不是有效 ISO 8601 时间: {text!r}") from exc


def _parse_trigger_instant(value: Any, tz: ZoneInfo, *, field_name: str) -> datetime:
    parsed = _parse_iso_datetime(value, field_name=field_name)
    if parsed.tzinfo is None:
        resolved = _resolve_local_wall(parsed, tz)
        if resolved is None:
            raise ScheduleValidationError(
                f"{field_name} 在时区 {tz.key} 中不存在（DST 跳变）: {parsed.isoformat()}"
            )
        return resolved
    return parsed.astimezone(UTC)


def _parse_state_instant(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = _parse_iso_datetime(text, field_name="next_run_at")
    except ScheduleValidationError:
        return None
    return _as_utc(parsed)


def _timezone_from_args(args: Mapping[str, Any], default_timezone: str) -> tuple[ZoneInfo, str]:
    for key in TIMEZONE_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            return _load_zone(name), name
    name = str(default_timezone or "UTC").strip() or "UTC"
    return _load_zone(name, field_name="default_timezone"), name


# ---------------------------------------------------------------------------
# Recurrence rules
# ---------------------------------------------------------------------------


class RecurrenceRule:
    """Common protocol for every trigger expression."""

    kind: ClassVar[str] = ""

    def next_after(self, after: datetime) -> datetime | None:  # pragma: no cover - protocol
        raise NotImplementedError

    def latest_at_or_before(self, moment: datetime) -> datetime | None:  # pragma: no cover
        raise NotImplementedError

    def previous_before(self, moment: datetime) -> datetime | None:
        return self.latest_at_or_before(moment - timedelta(microseconds=1))


@dataclass(frozen=True, slots=True)
class CronRule(RecurrenceRule):
    expression: str
    timezone: ZoneInfo
    second_at_beginning: bool = False

    kind: ClassVar[str] = "cron"

    def _croniter(self, wall: datetime):
        from croniter import croniter

        return croniter(
            self.expression,
            wall,
            second_at_beginning=self.second_at_beginning,
        )

    def next_after(self, after: datetime) -> datetime | None:
        from croniter import CroniterBadCronError, CroniterBadDateError

        wall = _local_wall(after, self.timezone)
        try:
            iterator = self._croniter(wall)
        except (CroniterBadCronError, ValueError) as exc:
            raise ScheduleValidationError(f"cron 表达式非法: {self.expression!r}") from exc
        for _ in range(MAX_RULE_SCAN):
            try:
                candidate = iterator.get_next(datetime)
            except (CroniterBadDateError, StopIteration, ValueError):
                return None
            resolved = _resolve_local_wall(candidate, self.timezone)
            if resolved is not None and resolved > after:
                return resolved
        return None

    def latest_at_or_before(self, moment: datetime) -> datetime | None:
        from croniter import CroniterBadCronError, CroniterBadDateError

        local = _as_utc(moment).astimezone(self.timezone).replace(tzinfo=None)
        wall = (
            local.replace(microsecond=0)
            if self.second_at_beginning
            else local.replace(second=0, microsecond=0)
        )
        try:
            from croniter import croniter

            if croniter.match(self.expression, wall, second_at_beginning=self.second_at_beginning):
                resolved = _resolve_local_wall(wall, self.timezone)
                if resolved is not None and resolved <= moment:
                    return resolved
            iterator = self._croniter(wall)
        except (CroniterBadCronError, ValueError) as exc:
            raise ScheduleValidationError(f"cron 表达式非法: {self.expression!r}") from exc
        for _ in range(MAX_RULE_SCAN):
            try:
                candidate = iterator.get_prev(datetime)
            except (CroniterBadDateError, StopIteration, ValueError):
                return None
            resolved = _resolve_local_wall(candidate, self.timezone)
            if resolved is not None and resolved <= moment:
                return resolved
        return None


@dataclass(frozen=True, slots=True)
class RRuleRule(RecurrenceRule):
    text: str
    timezone: ZoneInfo
    dtstart: datetime
    rule: Any = field(repr=False, compare=False)

    kind: ClassVar[str] = "rrule"

    def next_after(self, after: datetime) -> datetime | None:
        wall = _local_wall(after, self.timezone)
        try:
            candidate = self.rule.after(wall, inc=False)
        except (ValueError, OverflowError):
            return None
        for _ in range(MAX_RULE_SCAN):
            if candidate is None:
                return None
            resolved = _resolve_local_wall(candidate, self.timezone)
            if resolved is not None and resolved > after:
                return resolved
            try:
                candidate = self.rule.after(candidate, inc=False)
            except (ValueError, OverflowError):
                return None
        return None

    def latest_at_or_before(self, moment: datetime) -> datetime | None:
        wall = _local_wall(moment, self.timezone).replace(microsecond=0)
        try:
            candidate = self.rule.before(wall, inc=True)
        except (ValueError, OverflowError):
            return None
        for _ in range(MAX_RULE_SCAN):
            if candidate is None:
                return None
            resolved = _resolve_local_wall(candidate, self.timezone)
            if resolved is not None and resolved <= moment:
                return resolved
            try:
                candidate = self.rule.before(candidate, inc=False)
            except (ValueError, OverflowError):
                return None
        return None


@dataclass(frozen=True, slots=True)
class IntervalRule(RecurrenceRule):
    seconds: float
    anchor: datetime

    kind: ClassVar[str] = "interval"

    def next_after(self, after: datetime) -> datetime | None:
        anchor = _as_utc(self.anchor)
        elapsed = (_as_utc(after) - anchor).total_seconds()
        # Occurrences start one interval after the anchor, matching the
        # reference "every" rule; clamp so a future anchor cannot select an
        # occurrence before the anchor itself.
        steps = max(1, math.floor(elapsed / self.seconds) + 1)
        try:
            return anchor + timedelta(seconds=steps * self.seconds)
        except (OverflowError, ValueError):
            return None

    def latest_at_or_before(self, moment: datetime) -> datetime | None:
        anchor = _as_utc(self.anchor)
        elapsed = (_as_utc(moment) - anchor).total_seconds()
        if elapsed < 0:
            return None
        steps = math.floor(elapsed / self.seconds)
        try:
            return anchor + timedelta(seconds=steps * self.seconds)
        except (OverflowError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class DateRule(RecurrenceRule):
    at: datetime

    kind: ClassVar[str] = "date"

    def next_after(self, after: datetime) -> datetime | None:
        instant = _as_utc(self.at)
        return instant if instant > _as_utc(after) else None

    def latest_at_or_before(self, moment: datetime) -> datetime | None:
        instant = _as_utc(self.at)
        return instant if instant <= _as_utc(moment) else None


Rule = CronRule | RRuleRule | IntervalRule | DateRule


# ---------------------------------------------------------------------------
# Trigger parsing / canonicalization
# ---------------------------------------------------------------------------


def _string_value(value: Any, *, field_name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ScheduleValidationError(f"{field_name} 必须是字符串或数字")
    text = str(value).strip()
    if not text:
        raise ScheduleValidationError(f"{field_name} 不能为空")
    return text


def _apscheduler_field(value: Any, *, field_name: str, day_of_week: bool = False) -> str:
    if isinstance(value, bool) or value is None:
        raise ScheduleValidationError(f"{field_name} 不能是空值或布尔值")
    if isinstance(value, (list, tuple)):
        if not value:
            raise ScheduleValidationError(f"{field_name} 不能是空列表")
        return ",".join(
            _apscheduler_field(item, field_name=field_name, day_of_week=day_of_week)
            for item in value
        )
    if isinstance(value, int) and day_of_week and 0 <= value <= 6:
        return _WEEKDAY_NAMES[value]
    return _string_value(value, field_name=field_name)


def _cron_expression_from_args(args: Mapping[str, Any]) -> str:
    for key in CRON_EXPRESSION_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            expression = value.strip()
            break
    else:
        expression = ""

    if expression:
        fields = expression.split()
        if len(fields) not in (5, 6, 7):
            raise ScheduleValidationError(
                f"cron 表达式必须是 5/6/7 字段，得到 {len(fields)} 字段: {expression!r}"
            )
        from croniter import croniter

        second_at_beginning = len(fields) >= 6
        if not croniter.is_valid(expression, second_at_beginning=second_at_beginning):
            raise ScheduleValidationError(f"cron 表达式非法: {expression!r}")
        return expression

    unsupported = [
        key
        for key in args
        if key
        not in {
            *_CRON_FIELDS,
            *TIMEZONE_KEYS,
            *CRON_EXPRESSION_KEYS,
        }
    ]
    if unsupported:
        raise ScheduleValidationError(
            "cron trigger_args 包含不支持的字段: " + ", ".join(sorted(unsupported))
        )
    if not any(field_name in args for field_name in _CRON_FIELDS):
        raise ScheduleValidationError(
            "cron trigger_args 需要 expression，或至少一个 minute/hour/day/month/day_of_week 字段"
        )

    second = args.get("second")
    minute = _apscheduler_field(args.get("minute", 0), field_name="minute")
    hour = _apscheduler_field(args.get("hour", 0), field_name="hour")
    day = _apscheduler_field(args.get("day", "*"), field_name="day")
    month = _apscheduler_field(args.get("month", "*"), field_name="month")
    day_of_week = _apscheduler_field(
        args.get("day_of_week", "*"), field_name="day_of_week", day_of_week=True
    )

    if second is None:
        expression = f"{minute} {hour} {day} {month} {day_of_week}"
        second_at_beginning = False
    else:
        second_value = _apscheduler_field(second, field_name="second")
        expression = f"{second_value} {minute} {hour} {day} {month} {day_of_week}"
        second_at_beginning = True

    from croniter import croniter

    if not croniter.is_valid(expression, second_at_beginning=second_at_beginning):
        raise ScheduleValidationError(f"cron 表达式非法: {expression!r}")
    return expression


def _seconds_from_interval_args(args: Mapping[str, Any]) -> float:
    for key in ("every_seconds", "interval"):
        if key in args and args[key] is not None:
            try:
                seconds = float(args[key])
            except (TypeError, ValueError) as exc:
                raise ScheduleValidationError(f"{key} 必须是秒数") from exc
            if not math.isfinite(seconds) or seconds <= 0:
                raise ScheduleValidationError(f"{key} 必须 > 0")
            return seconds

    multipliers = {
        "weeks": 604800.0,
        "days": 86400.0,
        "hours": 3600.0,
        "minutes": 60.0,
        "seconds": 1.0,
    }
    total = 0.0
    for key, multiplier in multipliers.items():
        if key not in args or args[key] is None:
            continue
        try:
            value = float(args[key])
        except (TypeError, ValueError) as exc:
            raise ScheduleValidationError(f"{key} 必须是数字") from exc
        if not math.isfinite(value) or value < 0:
            raise ScheduleValidationError(f"{key} 必须 >= 0")
        total += value * multiplier
    if total <= 0:
        raise ScheduleValidationError(
            "interval trigger_args 需要 every_seconds/seconds/hours 等正数间隔"
        )
    return total


def _parse_rrule_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        raise ScheduleValidationError("RRULE 时间不能为空")
    if text.endswith("Z"):
        try:
            return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            return _parse_iso_datetime(text, field_name="RRULE 时间").astimezone(UTC)
    compact_formats = (
        "%Y%m%dT%H%M%S%z",
        "%Y%m%dT%H%M%S",
        "%Y%m%dT%H%M",
        "%Y%m%d",
    )
    for pattern in compact_formats:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return _parse_iso_datetime(text, field_name="RRULE 时间")


def _canonicalize_rrule(
    text: Any,
    tz: ZoneInfo,
    *,
    anchor: datetime,
    dtstart_override: Any = None,
) -> str:
    """Normalize ``DTSTART`` + ``RRULE`` into a wall-clock rule in *tz*.

    An aware ``DTSTART``/``UNTIL`` is converted to the schedule timezone's wall
    clock; a floating value is already a wall clock.  The resulting text is
    naive and is re-parsed with ``ignoretz=True`` by the caller.
    """
    raw_text = str(text or "").strip()
    if not raw_text:
        raise ScheduleValidationError("rrule 不能为空")

    dtstart_raw: str | None = None
    rrule_body: str | None = None
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("DTSTART"):
            if dtstart_raw is not None:
                raise ScheduleValidationError("rrule 只能包含一条 DTSTART 行")
            _, separator, value = line.partition(":")
            if not separator or not value.strip():
                raise ScheduleValidationError(f"DTSTART 行非法: {line!r}")
            dtstart_raw = value.strip()
            continue
        if upper.startswith("RRULE"):
            if rrule_body is not None:
                raise ScheduleValidationError("rrule 只能包含一条 RRULE 行")
            _, separator, value = line.partition(":")
            if not separator or not value.strip():
                raise ScheduleValidationError("RRULE 行缺少规则体")
            rrule_body = value.strip()
            continue
        if "FREQ=" in upper or upper.startswith("BY") or upper.startswith("INTERVAL"):
            if rrule_body is not None:
                raise ScheduleValidationError("rrule 只能包含一条规则体")
            rrule_body = line
            continue
        raise ScheduleValidationError(f"rrule 只支持 DTSTART + RRULE 两行，无法识别: {line!r}")

    if dtstart_override is not None:
        dtstart_raw = (
            dtstart_override.isoformat()
            if isinstance(dtstart_override, datetime)
            else str(dtstart_override).strip()
        )
    if dtstart_raw is None:
        dtstart_local = _local_wall(anchor, tz)
    else:
        parsed = _parse_rrule_datetime(dtstart_raw)
        dtstart_local = (
            parsed.astimezone(tz).replace(tzinfo=None) if parsed.tzinfo is not None else parsed
        )
    if dtstart_local.microsecond:
        dtstart_local = dtstart_local.replace(microsecond=0)

    if rrule_body is None:
        raise ScheduleValidationError("rrule 缺少 RRULE 行")

    def _until(match: re.Match[str]) -> str:
        raw_value = match.group(2)
        try:
            parsed = _parse_rrule_datetime(raw_value)
        except ScheduleValidationError:
            return match.group(0)
        if parsed.tzinfo is None:
            return match.group(0)
        local = parsed.astimezone(tz).replace(tzinfo=None)
        return match.group(1) + local.strftime("%Y%m%dT%H%M%S")

    body = _UNTIL_PATTERN.sub(_until, rrule_body)
    if "FREQ=" not in body.upper():
        raise ScheduleValidationError("rrule 缺少 FREQ 规则")
    return f"DTSTART:{dtstart_local.strftime('%Y%m%dT%H%M%S')}\nRRULE:{body}"


def build_rule(
    trigger_type: str,
    trigger_args: Mapping[str, Any] | None,
    *,
    default_timezone: str,
    anchor: datetime,
) -> tuple[Rule, dict[str, Any]]:
    """Parse a trigger into a rule and return its canonical serialized args."""
    if trigger_args is not None and not isinstance(trigger_args, Mapping):
        raise ScheduleValidationError("trigger_args 必须是对象")
    args = dict(trigger_args or {})
    trigger_kind = _enum_text(trigger_type)
    if trigger_kind not in TRIGGER_TYPES:
        raise ScheduleValidationError(
            f"trigger_type 必须是 {'|'.join(TRIGGER_TYPES)} 之一，得到 {trigger_kind!r}"
        )
    tz, tz_name = _timezone_from_args(args, default_timezone)

    if trigger_kind == "cron":
        rrule_text = next(
            (
                args[key]
                for key in RRULE_EXPRESSION_KEYS
                if isinstance(args.get(key), str) and str(args[key]).strip()
            ),
            None,
        )
        expression_candidate = next(
            (
                args[key]
                for key in CRON_EXPRESSION_KEYS
                if isinstance(args.get(key), str) and str(args[key]).strip()
            ),
            "",
        )
        is_rrule = rrule_text is not None or (
            isinstance(expression_candidate, str)
            and (
                expression_candidate.strip().upper().startswith(("RRULE", "DTSTART"))
                or "FREQ=" in expression_candidate.upper()
            )
        )
        if is_rrule:
            source = rrule_text if rrule_text is not None else expression_candidate
            canonical_text = _canonicalize_rrule(
                source,
                tz,
                anchor=anchor,
                dtstart_override=(
                    args.get("dtstart") if args.get("dtstart") not in (None, "") else None
                ),
            )
            try:
                from dateutil.rrule import rrule, rrulestr
            except (
                ImportError
            ) as exc:  # pragma: no cover - python-dateutil is a declared runtime dep
                raise ScheduleValidationError("处理 RRULE 需要 python-dateutil") from exc
            try:
                parsed_rule = rrulestr(canonical_text, ignoretz=True)
            except (ValueError, TypeError) as exc:
                raise ScheduleValidationError(f"rrule 非法: {exc}") from exc
            if not isinstance(parsed_rule, rrule):
                raise ScheduleValidationError("rrule 必须是单条规则（不支持多规则集合）")
            canonical_args = dict(args)
            canonical_args.pop("recurrence", None)
            canonical_args["rrule"] = canonical_text
            canonical_args["timezone"] = tz_name
            return (
                RRuleRule(
                    text=canonical_text,
                    timezone=tz,
                    dtstart=_parse_rrule_datetime(canonical_text.splitlines()[0].split(":", 1)[1]),
                    rule=parsed_rule,
                ),
                canonical_args,
            )

        expression = _cron_expression_from_args(args)
        fields = expression.split()
        second_at_beginning = len(fields) >= 6
        canonical_args = dict(args)
        canonical_args["expression"] = expression
        canonical_args["timezone"] = tz_name
        return (
            CronRule(
                expression=expression,
                timezone=tz,
                second_at_beginning=second_at_beginning,
            ),
            canonical_args,
        )

    if trigger_kind == "interval":
        seconds = _seconds_from_interval_args(args)
        anchor_raw = next(
            (
                args[key]
                for key in ("anchor", "start_at", "start_date")
                if args.get(key) is not None
            ),
            None,
        )
        interval_anchor = (
            _parse_trigger_instant(anchor_raw, tz, field_name="anchor")
            if anchor_raw is not None
            else _as_utc(anchor)
        )
        canonical_args = dict(args)
        canonical_args["anchor"] = iso(interval_anchor)
        return IntervalRule(seconds=seconds, anchor=interval_anchor), canonical_args

    # date
    raw_value = next(
        (args[key] for key in DATE_VALUE_KEYS if args.get(key) not in (None, "")),
        None,
    )
    if raw_value is None:
        raise ScheduleValidationError(
            "date trigger_args 需要 at/run_time/run_date 之一（ISO 8601 时间）"
        )
    at = _parse_trigger_instant(raw_value, tz, field_name="trigger_args.at")
    canonical_args = dict(args)
    canonical_args["timezone"] = tz_name
    return DateRule(at=at), canonical_args


def _rule_anchor(record: Mapping[str, Any], *, now: datetime) -> datetime:
    trigger_args = record.get("trigger_args") or {}
    if isinstance(trigger_args, Mapping):
        raw_anchor = trigger_args.get("anchor")
        if raw_anchor:
            try:
                return _parse_trigger_instant(raw_anchor, _load_zone("UTC"), field_name="anchor")
            except ScheduleValidationError:
                pass
    created = _parse_state_instant(record.get("created_at"))
    return created or now


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def _normalize_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise ScheduleValidationError("name 不能为空")
    return name


def _normalize_action(value: Any) -> str:
    action = str(value or "").strip()
    if not action.startswith("agent:"):
        raise ScheduleValidationError("action 必须是 'agent:<message>'")
    if not action[len("agent:") :].strip():
        raise ScheduleValidationError("action 的 agent 消息不能为空")
    return action


def _normalize_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        raise ScheduleValidationError("tags 必须是字符串数组")
    return [str(item).strip() for item in value if str(item).strip()]


def _message_from_action(action: str) -> str:
    return action[len("agent:") :].strip() if action.startswith("agent:") else action


def _failure_summary(result: Any) -> str:
    if isinstance(result, str):
        stripped = result.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                return ""
            return _failure_summary(parsed)
        return ""
    if isinstance(result, Mapping):
        if result.get("ok") is False or result.get("success") is False:
            detail = result.get("error") or result.get("message") or "dispatch reported failure"
            return str(detail)[:_MAX_ERROR_CHARS]
        error = result.get("error")
        if error:
            return str(error).strip()[:_MAX_ERROR_CHARS]
    return ""


def _session_from_result(result: Any) -> str:
    if isinstance(result, Mapping):
        for key in ("session_id", "conversation_id", "targetSessionId"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


class ScheduleEngine:
    """Durable schedule lifecycle + a ``tick`` driver over an injected dispatch."""

    def __init__(
        self,
        store: ScheduleStore | str | Path | None = None,
        *,
        dispatch: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        goal_dispatch: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        default_timezone: str = "UTC",
        clock: Callable[[], datetime] | None = None,
        history_limit: int = DEFAULT_HISTORY_LIMIT,
        audit_limit: int = DEFAULT_AUDIT_LIMIT,
        failure_backoff_base_seconds: float = DEFAULT_FAILURE_BACKOFF_BASE_SECONDS,
        failure_backoff_factor: float = DEFAULT_FAILURE_BACKOFF_FACTOR,
        failure_backoff_max_seconds: float = DEFAULT_FAILURE_BACKOFF_MAX_SECONDS,
        misfire_grace_seconds: float = DEFAULT_MISFIRE_GRACE_SECONDS,
    ) -> None:
        self._store = (
            store
            if isinstance(store, ScheduleStore)
            else ScheduleStore(store)  # a path, or None for the default data path
        )
        self._dispatch = dispatch
        self._goal_dispatch = goal_dispatch
        self._default_timezone = str(default_timezone or "UTC").strip() or "UTC"
        _load_zone(self._default_timezone, field_name="default_timezone")
        self._clock = clock or (lambda: datetime.now(UTC))
        self._history_limit = min(max(1, int(history_limit)), MAX_HISTORY_LIMIT)
        self._audit_limit = min(max(1, int(audit_limit)), MAX_AUDIT_LIMIT)
        self._backoff_base = max(0.0, float(failure_backoff_base_seconds))
        self._backoff_factor = max(1.0, float(failure_backoff_factor))
        self._backoff_max = max(0.0, float(failure_backoff_max_seconds))
        self._misfire_grace = max(0.0, float(misfire_grace_seconds))
        self._inflight: set[str] = set()
        self._recovery_report: list[dict[str, Any]] = []
        self._recover()

    # -- wiring -------------------------------------------------------------

    @property
    def store(self) -> ScheduleStore:
        return self._store

    @property
    def path(self):
        return self._store.path

    @property
    def default_timezone(self) -> str:
        return self._default_timezone

    def set_dispatch(self, dispatch: Callable[[dict[str, Any]], Awaitable[Any]] | None) -> None:
        self._dispatch = dispatch

    def set_goal_dispatch(
        self, dispatch: Callable[[dict[str, Any]], Awaitable[Any]] | None
    ) -> None:
        """Wire the goal-row handler (execute → judge → continue).

        A goal row is recognised by ``action == "goal"`` or the internal
        ``agent:__atlas_goal__:`` spelling.  Until this is wired, goal rows fall
        through to the plain turn dispatch, which keeps read-only installs and
        older tests working; production wires
        :class:`atlas.automation.goal_judge.GoalCycleRunner` here.
        """
        self._goal_dispatch = dispatch

    @property
    def has_goal_dispatch(self) -> bool:
        return self._goal_dispatch is not None

    def _now(self, now: datetime | None = None) -> datetime:
        value = now if now is not None else self._clock()
        if not isinstance(value, datetime):
            raise ScheduleRuntimeError("clock 必须返回 datetime")
        return _as_utc(value)

    # -- state helpers ------------------------------------------------------

    def _rule_for(self, record: Mapping[str, Any], *, now: datetime) -> tuple[Rule, dict[str, Any]]:
        return build_rule(
            str(record.get("trigger_type") or ""),
            record.get("trigger_args") if isinstance(record.get("trigger_args"), dict) else {},
            default_timezone=self._default_timezone,
            anchor=_rule_anchor(record, now=now),
        )

    def _trim_history(self, record: dict[str, Any]) -> None:
        runs = record.setdefault("runs", [])
        if len(runs) > self._history_limit:
            del runs[: len(runs) - self._history_limit]
            record["history_pruned"] = True

    def _append_audit(
        self,
        state: dict[str, Any],
        at: datetime,
        action: str,
        task_id: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        entries = state.setdefault("audit", [])
        entries.append(
            {
                "at": iso(at),
                "action": action,
                "task_id": str(task_id or ""),
                "detail": dict(detail or {}),
            }
        )
        if len(entries) > self._audit_limit:
            del entries[: len(entries) - self._audit_limit]

    def _backoff_seconds(self, failures: int) -> float:
        if failures <= 0:
            return 0.0
        try:
            raw = self._backoff_base * (self._backoff_factor ** (failures - 1))
        except OverflowError:
            return self._backoff_max
        if not math.isfinite(raw):
            return self._backoff_max
        return min(self._backoff_max, raw)

    @staticmethod
    def _new_run_entry(
        *,
        run_id: str,
        rule: Rule,
        scheduled_for: datetime,
        started_at: datetime,
        status: str,
        reason: str,
        session_id: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "scheduled_for": iso(scheduled_for),
            "trigger_kind": rule.kind,
            "reason": reason,
            "session_id": session_id,
            "started_at": iso(started_at),
            "finished_at": iso(started_at) if status == "skipped" else "",
            "duration_ms": 0,
            "status": status,
            "error": error[:_MAX_ERROR_CHARS],
        }

    # -- lifecycle ----------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        id: str | None = None,
        description: str = "",
        trigger_type: str = "cron",
        trigger_args: Mapping[str, Any] | None = None,
        action: str = "",
        tags: list[str] | tuple[str, ...] | set[str] | None = None,
        status: str = "active",
        misfire_policy: str = "fire_once",
        max_catch_up: int = DEFAULT_MAX_CATCH_UP,
        skip_if_running: bool = True,
        session_id: str = "",
        max_runs: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_utc = self._now(now)
        task_id = str(id or "").strip() or uuid.uuid4().hex[:12]
        if not ID_PATTERN.fullmatch(task_id):
            raise ScheduleValidationError("id 只能包含字母、数字、'_' 或 '-'，长度 1-100")
        task_name = _normalize_name(name)
        normalized_action = _normalize_action(action)
        normalized_tags = _normalize_tags(tags)
        trigger_kind = _enum_text(trigger_type)
        if trigger_kind not in TRIGGER_TYPES:
            raise ScheduleValidationError(
                f"trigger_type 必须是 {'|'.join(TRIGGER_TYPES)} 之一，得到 {trigger_kind!r}"
            )
        task_status = _enum_text(status)
        if task_status not in TASK_STATUSES:
            raise ScheduleValidationError(
                f"status 必须是 {'|'.join(TASK_STATUSES)} 之一，得到 {task_status!r}"
            )
        policy = str(misfire_policy or "").strip()
        if policy not in MISFIRE_POLICIES:
            raise ScheduleValidationError(
                f"misfire_policy 必须是 {'|'.join(MISFIRE_POLICIES)} 之一"
            )
        if isinstance(max_catch_up, bool):
            raise ScheduleValidationError("max_catch_up 必须是整数")
        catch_up_bound = int(max_catch_up)
        if not 1 <= catch_up_bound <= MAX_MAX_CATCH_UP:
            raise ScheduleValidationError(f"max_catch_up 必须在 1..{MAX_MAX_CATCH_UP} 之间")
        if max_runs is not None and (isinstance(max_runs, bool) or int(max_runs) < 1):
            raise ScheduleValidationError("max_runs 必须是正整数")
        max_runs_bound = int(max_runs) if max_runs is not None else None

        rule, canonical_args = build_rule(
            trigger_kind,
            trigger_args,
            default_timezone=self._default_timezone,
            anchor=now_utc,
        )
        next_run_at = ""
        if task_status == "active":
            first = rule.next_after(now_utc)
            if first is None:
                raise ScheduleValidationError(
                    "trigger 没有未来 occurrence（时间已过或规则永不命中）"
                )
            next_run_at = iso(first)

        record = normalize_schedule_record(
            {
                "id": task_id,
                "name": task_name,
                "description": str(description or ""),
                "trigger_type": trigger_kind,
                "trigger_args": canonical_args,
                "action": normalized_action,
                "tags": normalized_tags,
                "status": task_status,
                "created_at": iso(now_utc),
                "updated_at": iso(now_utc),
                "last_run_at": "",
                "next_run_at": next_run_at,
                "run_count": 0,
                "max_runs": max_runs_bound,
                "runs": [],
                "misfire_policy": policy,
                "max_catch_up": catch_up_bound,
                "skip_if_running": bool(skip_if_running),
                "session_id": str(session_id or ""),
                "consecutive_failures": 0,
                "backoff_until": "",
                "backoff_seconds": 0.0,
                "retry_pending": False,
                "terminal": False,
            },
            task_id=task_id,
        )

        def commit(state: dict[str, Any]) -> dict[str, Any]:
            if task_id in state["tasks"]:
                raise ScheduleConflictError(f"schedule 已存在: {task_id}")
            state["tasks"][task_id] = record
            self._append_audit(
                state,
                now_utc,
                "create",
                task_id,
                {
                    "trigger_type": trigger_kind,
                    "status": task_status,
                    "next_run_at": next_run_at,
                },
            )
            return record

        stored = self._store.mutate(commit)
        return public_task_view(stored)

    def update(
        self,
        task_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        trigger_type: str | None = None,
        trigger_args: Mapping[str, Any] | None = None,
        action: str | None = None,
        tags: list[str] | tuple[str, ...] | set[str] | None = None,
        status: str | None = None,
        misfire_policy: str | None = None,
        max_catch_up: int | None = None,
        skip_if_running: bool | None = None,
        session_id: str | None = None,
        max_runs: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_utc = self._now(now)
        changed: list[str] = []

        def commit(state: dict[str, Any]) -> dict[str, Any]:
            raw = state["tasks"].get(task_id)
            if raw is None:
                raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
            record = normalize_schedule_record(raw, task_id=task_id)
            trigger_changed = False

            if name is not None:
                record["name"] = _normalize_name(name)
                changed.append("name")
            if description is not None:
                record["description"] = str(description)
                changed.append("description")
            if action is not None:
                record["action"] = _normalize_action(action)
                changed.append("action")
            if tags is not None:
                record["tags"] = _normalize_tags(tags)
                changed.append("tags")
            if session_id is not None:
                record["session_id"] = str(session_id)
                changed.append("session_id")
            if misfire_policy is not None:
                policy = str(misfire_policy).strip()
                if policy not in MISFIRE_POLICIES:
                    raise ScheduleValidationError(
                        f"misfire_policy 必须是 {'|'.join(MISFIRE_POLICIES)} 之一"
                    )
                record["misfire_policy"] = policy
                changed.append("misfire_policy")
            if max_catch_up is not None:
                if isinstance(max_catch_up, bool):
                    raise ScheduleValidationError("max_catch_up 必须是整数")
                bound = int(max_catch_up)
                if not 1 <= bound <= MAX_MAX_CATCH_UP:
                    raise ScheduleValidationError(f"max_catch_up 必须在 1..{MAX_MAX_CATCH_UP} 之间")
                record["max_catch_up"] = bound
                changed.append("max_catch_up")
            if skip_if_running is not None:
                record["skip_if_running"] = bool(skip_if_running)
                changed.append("skip_if_running")
            if max_runs is not None:
                if isinstance(max_runs, bool) or int(max_runs) < 1:
                    raise ScheduleValidationError("max_runs 必须是正整数")
                record["max_runs"] = int(max_runs)
                changed.append("max_runs")

            new_trigger_type = (
                _enum_text(trigger_type) if trigger_type is not None else record["trigger_type"]
            )
            if trigger_type is not None and new_trigger_type not in TRIGGER_TYPES:
                raise ScheduleValidationError(f"trigger_type 必须是 {'|'.join(TRIGGER_TYPES)} 之一")
            if trigger_args is not None and not isinstance(trigger_args, Mapping):
                raise ScheduleValidationError("trigger_args 必须是对象")
            if trigger_type is not None or trigger_args is not None:
                rule, canonical_args = build_rule(
                    new_trigger_type,
                    trigger_args if trigger_args is not None else record["trigger_args"],
                    default_timezone=self._default_timezone,
                    anchor=now_utc,
                )
                record["trigger_type"] = new_trigger_type
                record["trigger_args"] = canonical_args
                trigger_changed = True
                changed.append("trigger")
            else:
                rule = None

            requested_status = _enum_text(status) if status is not None else None
            if requested_status is not None and requested_status not in TASK_STATUSES:
                raise ScheduleValidationError(f"status 必须是 {'|'.join(TASK_STATUSES)} 之一")

            if requested_status == "paused":
                record["status"] = "paused"
                record["next_run_at"] = ""
                record["retry_pending"] = False
                record["backoff_until"] = ""
                record["backoff_seconds"] = 0.0
                changed.append("status")
            elif requested_status == "active":
                if record["terminal"] and not trigger_changed:
                    raise ScheduleConflictError(f"已取消的 schedule 不能直接恢复: {task_id}")
                if rule is None:
                    rule, canonical_args = self._rule_for(record, now=now_utc)
                    record["trigger_args"] = canonical_args
                next_run = rule.next_after(now_utc)
                if next_run is None:
                    raise ScheduleValidationError("trigger 没有未来 occurrence，无法恢复")
                record["status"] = "active"
                record["terminal"] = False
                record["next_run_at"] = iso(next_run)
                record["retry_pending"] = False
                record["backoff_until"] = ""
                record["backoff_seconds"] = 0.0
                changed.append("status")

            if trigger_changed:
                target_status = record["status"]
                if target_status == "active":
                    if rule is None:
                        rule, canonical_args = self._rule_for(record, now=now_utc)
                        record["trigger_args"] = canonical_args
                    next_run = rule.next_after(now_utc)
                    if next_run is None:
                        raise ScheduleValidationError("trigger 没有未来 occurrence")
                    record["next_run_at"] = iso(next_run)
                else:
                    record["next_run_at"] = ""
                record["terminal"] = False
                record["consecutive_failures"] = 0
                record["backoff_until"] = ""
                record["backoff_seconds"] = 0.0
                record["retry_pending"] = False
                record["invalid_reason"] = ""

            record["updated_at"] = iso(now_utc)
            self._trim_history(record)
            state["tasks"][task_id] = record
            self._append_audit(
                state,
                now_utc,
                "update",
                task_id,
                {"fields": sorted(set(changed))},
            )
            return record

        return public_task_view(self._store.mutate(commit))

    def pause(self, task_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        now_utc = self._now(now)

        def commit(state: dict[str, Any]) -> dict[str, Any]:
            raw = state["tasks"].get(task_id)
            if raw is None:
                raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
            record = normalize_schedule_record(raw, task_id=task_id)
            if record["status"] == "paused":
                return record
            record["status"] = "paused"
            record["next_run_at"] = ""
            record["retry_pending"] = False
            record["backoff_until"] = ""
            record["backoff_seconds"] = 0.0
            record["updated_at"] = iso(now_utc)
            state["tasks"][task_id] = record
            self._append_audit(state, now_utc, "pause", task_id)
            return record

        return public_task_view(self._store.mutate(commit))

    def resume(self, task_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        now_utc = self._now(now)

        def commit(state: dict[str, Any]) -> dict[str, Any]:
            raw = state["tasks"].get(task_id)
            if raw is None:
                raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
            record = normalize_schedule_record(raw, task_id=task_id)
            if record["terminal"]:
                raise ScheduleConflictError(f"已结束的 schedule 不能恢复: {task_id}")
            if record["status"] == "active" and record["next_run_at"]:
                return record
            rule, canonical_args = self._rule_for(record, now=now_utc)
            next_run = rule.next_after(now_utc)
            if next_run is None:
                raise ScheduleValidationError("trigger 没有未来 occurrence，无法恢复")
            record["trigger_args"] = canonical_args
            record["status"] = "active"
            record["next_run_at"] = iso(next_run)
            record["retry_pending"] = False
            record["backoff_until"] = ""
            record["backoff_seconds"] = 0.0
            record["consecutive_failures"] = 0
            record["invalid_reason"] = ""
            record["updated_at"] = iso(now_utc)
            state["tasks"][task_id] = record
            self._append_audit(state, now_utc, "resume", task_id)
            return record

        return public_task_view(self._store.mutate(commit))

    def cancel(self, task_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        now_utc = self._now(now)

        def commit(state: dict[str, Any]) -> dict[str, Any]:
            raw = state["tasks"].get(task_id)
            if raw is None:
                raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
            record = normalize_schedule_record(raw, task_id=task_id)
            record["status"] = "paused"
            record["terminal"] = True
            record["next_run_at"] = ""
            record["retry_pending"] = False
            record["backoff_until"] = ""
            record["backoff_seconds"] = 0.0
            record["updated_at"] = iso(now_utc)
            state["tasks"][task_id] = record
            self._append_audit(state, now_utc, "cancel", task_id)
            return record

        return public_task_view(self._store.mutate(commit))

    def delete(self, task_id: str, *, now: datetime | None = None) -> bool:
        now_utc = self._now(now)

        def commit(state: dict[str, Any]) -> bool:
            if task_id not in state["tasks"]:
                return False
            del state["tasks"][task_id]
            self._append_audit(state, now_utc, "delete", task_id)
            return True

        return self._store.mutate(commit)

    # -- queries ------------------------------------------------------------

    def list(
        self,
        *,
        status: str | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        state = self._store.snapshot()
        normalized_status = _enum_text(status) if status is not None else None
        if normalized_status is not None and normalized_status not in TASK_STATUSES:
            raise ScheduleValidationError(f"status 必须是 {'|'.join(TASK_STATUSES)} 之一")
        result: list[dict[str, Any]] = []
        for task_id in sorted(state["tasks"]):
            record = normalize_schedule_record(state["tasks"][task_id], task_id=task_id)
            if normalized_status is not None and record["status"] != normalized_status:
                continue
            if tag is not None and tag not in record["tags"]:
                continue
            result.append(public_task_view(record))
        return result

    def get(self, task_id: str) -> dict[str, Any] | None:
        state = self._store.snapshot()
        raw = state["tasks"].get(task_id)
        if raw is None:
            return None
        return public_task_view(normalize_schedule_record(raw, task_id=task_id))

    def history(
        self,
        task_id: str,
        *,
        limit: int = 50,
        before: str | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_HISTORY_LIMIT
        ):
            raise ScheduleValidationError("limit 必须在 1..1000 之间")
        state = self._store.snapshot()
        raw = state["tasks"].get(task_id)
        if raw is None:
            raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
        record = normalize_schedule_record(raw, task_id=task_id)
        runs = record["runs"]
        if before is None:
            end = len(runs)
        else:
            end = next(
                (index for index, entry in enumerate(runs) if entry["run_id"] == before),
                -1,
            )
            if end < 0:
                raise ScheduleValidationError(f"未知的 history cursor: {before!r}")
        start = max(0, end - limit)
        page = [dict(entry) for entry in reversed(runs[start:end])]
        return {
            "task_id": task_id,
            "records": page,
            "total": len(runs),
            "limit": limit,
            "next_before": page[-1]["run_id"] if page and start > 0 else "",
            "earlier_records_pruned": bool(record["history_pruned"]),
        }

    def audit(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_AUDIT_LIMIT
        ):
            raise ScheduleValidationError("limit 必须在 1..2000 之间")
        state = self._store.snapshot()
        entries = state.get("audit") or []
        return [dict(entry) for entry in reversed(entries[-limit:])]

    def recovery_report(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._recovery_report]

    # -- startup recovery ---------------------------------------------------

    def _recover(self) -> None:
        now = self._now()
        state = self._store.snapshot()
        report: list[dict[str, Any]] = []
        changed = False

        for task_id in sorted(state["tasks"]):
            record = normalize_schedule_record(state["tasks"][task_id], task_id=task_id)
            state["tasks"][task_id] = record
            try:
                rule, canonical_args = self._rule_for(record, now=now)
            except ScheduleValidationError as exc:
                record["status"] = "paused"
                record["terminal"] = True
                record["next_run_at"] = ""
                record["invalid_reason"] = str(exc)
                record["updated_at"] = iso(now)
                self._append_audit(state, now, "invalid_rule", task_id, {"error": str(exc)})
                report.append({"task_id": task_id, "action": "invalid_rule", "error": str(exc)})
                changed = True
                continue

            if record["trigger_args"] != canonical_args:
                record["trigger_args"] = canonical_args
                changed = True

            interrupted = [entry for entry in record["runs"] if entry["status"] == "running"]
            for entry in interrupted:
                entry["status"] = "error"
                entry["error"] = "interrupted_by_restart"
                entry["finished_at"] = iso(now)
                started = _parse_state_instant(entry["started_at"])
                entry["duration_ms"] = (
                    max(0, int((now - started).total_seconds() * 1000))
                    if started is not None
                    else 0
                )
                record["consecutive_failures"] += 1
                backoff = self._backoff_seconds(record["consecutive_failures"])
                backoff_until = now + timedelta(seconds=backoff)
                record["last_status"] = "error"
                record["last_error"] = "interrupted_by_restart"
                record["last_run_at"] = entry["started_at"] or iso(now)
                record["backoff_seconds"] = backoff
                record["backoff_until"] = iso(backoff_until)
                record["inflight_run_id"] = ""
                if record["status"] == "active" and not record["terminal"]:
                    if rule.kind == "date":
                        record["terminal"] = True
                        record["next_run_at"] = ""
                    else:
                        candidate = rule.next_after(now)
                        current = _parse_state_instant(record["next_run_at"])
                        choices = [item for item in (candidate, current, backoff_until) if item]
                        if candidate is None and current is None:
                            record["terminal"] = True
                            record["next_run_at"] = ""
                        else:
                            record["next_run_at"] = iso(max(choices))
                report.append(
                    {
                        "task_id": task_id,
                        "action": "interrupted_run",
                        "run_id": entry["run_id"],
                    }
                )
                self._append_audit(
                    state,
                    now,
                    "recover_interrupted",
                    task_id,
                    {"run_id": entry["run_id"]},
                )
                changed = True

            if record["status"] != "active" or record["terminal"]:
                continue

            current_next = _parse_state_instant(record["next_run_at"])
            if current_next is None:
                if rule.kind == "date":
                    record["next_run_at"] = iso(rule.at)
                    current_next = rule.at
                else:
                    candidate = rule.next_after(now)
                    if candidate is None:
                        record["terminal"] = True
                        record["next_run_at"] = ""
                        report.append({"task_id": task_id, "action": "exhausted"})
                        self._append_audit(state, now, "exhausted", task_id)
                        changed = True
                        continue
                    record["next_run_at"] = iso(candidate)
                    current_next = candidate
                changed = True
            if current_next <= now:
                report.append(
                    {
                        "task_id": task_id,
                        "action": "overdue",
                        "next_run_at": iso(current_next),
                    }
                )

        if changed:
            state["updated_at"] = iso(now)
            self._store.replace(state)
        self._recovery_report = report

    # -- tick ---------------------------------------------------------------

    async def tick(self, now: datetime | None = None) -> dict[str, Any]:
        """Fire every active task whose reserved occurrence is due at *now*.

        State is reserved synchronously before the first ``await``: a second
        ticker sees the advanced ``next_run_at`` (or the reentry lock) and
        cannot replay an occurrence.  Dispatch coroutines run concurrently
        across tasks and sequentially within one task so catch-up deliveries
        keep their scheduled order.
        """
        now_utc = self._now(now)
        snapshot = self._store.snapshot()
        due_ids: list[str] = []
        for task_id, raw in snapshot["tasks"].items():
            record = normalize_schedule_record(raw, task_id=task_id)
            if record["status"] != "active" or record["terminal"]:
                continue
            next_run = _parse_state_instant(record["next_run_at"])
            if next_run is None or next_run <= now_utc:
                due_ids.append(task_id)
        if not due_ids:
            return {
                "now": iso(now_utc),
                "due": 0,
                "fired": [],
                "skipped": [],
                "failed": [],
                "next": {},
            }
        if self._dispatch is None:
            raise ScheduleRuntimeError("dispatch 尚未接线，无法运行 tick")

        plans: list[dict[str, Any]] = []
        fired_meta: list[dict[str, Any]] = []
        skipped_meta: list[dict[str, Any]] = []

        def reserve(state: dict[str, Any]) -> None:
            for task_id in due_ids:
                raw = state["tasks"].get(task_id)
                if raw is None:
                    continue
                record = normalize_schedule_record(raw, task_id=task_id)
                state["tasks"][task_id] = record
                if record["status"] != "active" or record["terminal"]:
                    continue
                try:
                    rule, canonical_args = self._rule_for(record, now=now_utc)
                    record["trigger_args"] = canonical_args
                except ScheduleValidationError as exc:
                    record["status"] = "paused"
                    record["terminal"] = True
                    record["next_run_at"] = ""
                    record["invalid_reason"] = str(exc)
                    record["updated_at"] = iso(now_utc)
                    self._append_audit(state, now_utc, "invalid_rule", task_id, {"error": str(exc)})
                    continue

                next_run = _parse_state_instant(record["next_run_at"])
                if next_run is None:
                    if rule.kind == "date":
                        next_run = rule.at
                    else:
                        next_run = rule.next_after(now_utc)
                    if next_run is None:
                        record["terminal"] = True
                        record["next_run_at"] = ""
                        record["updated_at"] = iso(now_utc)
                        self._append_audit(state, now_utc, "exhausted", task_id)
                        continue
                    record["next_run_at"] = iso(next_run)
                if next_run > now_utc:
                    continue

                # The count is reserved atomically with each run entry below.
                # Once exhausted, freeze the schedule before dispatch so a
                # second ticker cannot reserve another occurrence.
                max_runs = record.get("max_runs")
                if max_runs is not None and record["run_count"] >= int(max_runs):
                    record["status"] = "paused"
                    record["next_run_at"] = ""
                    record["updated_at"] = iso(now_utc)
                    self._append_audit(state, now_utc, "max_runs_reached", task_id,
                                       {"max_runs": int(max_runs)})
                    continue

                if record["skip_if_running"] and task_id in self._inflight:
                    next_after = rule.next_after(now_utc)
                    record["next_run_at"] = iso(next_after) if next_after else ""
                    record["terminal"] = next_after is None
                    record["retry_pending"] = False
                    record["backoff_until"] = ""
                    record["backoff_seconds"] = 0.0
                    record["runs"].append(
                        self._new_run_entry(
                            run_id=f"{task_id}-{uuid.uuid4().hex[:12]}",
                            rule=rule,
                            scheduled_for=next_run,
                            started_at=now_utc,
                            status="skipped",
                            reason="reentry_skip",
                            session_id=record["session_id"],
                            error="previous run is still active",
                        )
                    )
                    self._trim_history(record)
                    record["updated_at"] = iso(now_utc)
                    skipped_meta.append(
                        {
                            "task_id": task_id,
                            "scheduled_for": iso(next_run),
                            "reason": "reentry_skip",
                        }
                    )
                    continue

                on_time = (now_utc - next_run) <= timedelta(seconds=self._misfire_grace)
                policy = record["misfire_policy"]
                is_retry = bool(record["retry_pending"])
                fires: list[tuple[datetime, str]] = []
                if on_time:
                    fires = [(next_run, "retry" if is_retry else "scheduled")]
                else:
                    latest = rule.latest_at_or_before(now_utc)
                    if latest is None or latest < next_run:
                        latest = next_run
                    if policy == "skip":
                        record["runs"].append(
                            self._new_run_entry(
                                run_id=f"{task_id}-{uuid.uuid4().hex[:12]}",
                                rule=rule,
                                scheduled_for=latest,
                                started_at=now_utc,
                                status="skipped",
                                reason="misfire_skip",
                                session_id=record["session_id"],
                                error="misfire policy skip",
                            )
                        )
                        self._trim_history(record)
                        skipped_meta.append(
                            {
                                "task_id": task_id,
                                "scheduled_for": iso(latest),
                                "reason": "misfire_skip",
                            }
                        )
                    elif policy == "fire_once":
                        fires = [(latest, "fire_once")]
                    else:  # catch_up
                        occurrences = [latest]
                        cursor = latest
                        while len(occurrences) < int(record["max_catch_up"]):
                            older = rule.latest_at_or_before(cursor - timedelta(microseconds=1))
                            if older is None or older < next_run or older >= cursor:
                                break
                            occurrences.append(older)
                            cursor = older
                        occurrences.reverse()
                        fires = [(item, "catch_up") for item in occurrences]

                next_after = rule.next_after(now_utc)
                if next_after is None:
                    record["terminal"] = True
                    record["next_run_at"] = ""
                else:
                    record["next_run_at"] = iso(next_after)
                record["retry_pending"] = False
                record["backoff_until"] = ""
                record["backoff_seconds"] = 0.0

                if fires:
                    if max_runs is not None:
                        remaining = max(0, int(max_runs) - int(record["run_count"]))
                        fires = fires[:remaining]
                        if not fires:
                            record["status"] = "paused"
                            record["next_run_at"] = ""
                            continue
                    run_entries: list[dict[str, Any]] = []
                    for occurrence, reason in fires:
                        run_id = f"{task_id}-{uuid.uuid4().hex[:12]}"
                        entry = self._new_run_entry(
                            run_id=run_id,
                            rule=rule,
                            scheduled_for=occurrence,
                            started_at=now_utc,
                            status="running",
                            reason=reason,
                            session_id=record["session_id"],
                        )
                        record["runs"].append(entry)
                        run_entries.append(entry)
                        fired_meta.append(
                            {
                                "task_id": task_id,
                                "run_id": run_id,
                                "scheduled_for": iso(occurrence),
                                "reason": reason,
                            }
                        )
                    record["run_count"] += len(run_entries)
                    if max_runs is not None and record["run_count"] >= int(max_runs):
                        record["status"] = "paused"
                        record["next_run_at"] = ""
                        self._append_audit(state, now_utc, "max_runs_reached", task_id,
                                           {"max_runs": int(max_runs)})
                    record["inflight_run_id"] = run_entries[-1]["run_id"]
                    self._trim_history(record)
                    plans.append(
                        {
                            "task_id": task_id,
                            "rule": rule,
                            "fires": [
                                (entry["run_id"], occurrence, reason)
                                for entry, (occurrence, reason) in zip(run_entries, fires)
                            ],
                            "view": public_task_view(record),
                            "session_id": record["session_id"],
                        }
                    )
                record["updated_at"] = iso(now_utc)

        self._store.mutate(reserve)
        if not plans:
            return {
                "now": iso(now_utc),
                "due": len(due_ids),
                "fired": fired_meta,
                "skipped": skipped_meta,
                "failed": [],
                "next": {},
            }

        for plan in plans:
            self._inflight.add(plan["task_id"])
        try:
            results = await asyncio.gather(
                *(self._run_plan(plan) for plan in plans),
                return_exceptions=True,
            )
        finally:
            for plan in plans:
                self._inflight.discard(plan["task_id"])

        failed_meta: list[dict[str, Any]] = []
        for result in results:
            if isinstance(result, BaseException):
                failed_meta.append({"error": f"{type(result).__name__}: {result}"})
            else:
                failed_meta.extend(result)

        final = self._store.snapshot()
        next_map: dict[str, str] = {}
        for plan in plans:
            record = final["tasks"].get(plan["task_id"])
            if record is not None:
                next_map[plan["task_id"]] = str(record.get("next_run_at") or "")

        return {
            "now": iso(now_utc),
            "due": len(due_ids),
            "fired": fired_meta,
            "skipped": skipped_meta,
            "failed": failed_meta,
            "next": next_map,
        }

    async def _run_plan(self, plan: Mapping[str, Any]) -> list[dict[str, Any]]:
        task_id = str(plan["task_id"])
        rule: Rule = plan["rule"]
        view: dict[str, Any] = plan["view"]
        failures: list[dict[str, Any]] = []
        for run_id, occurrence, reason in plan["fires"]:
            payload = self.build_payload(
                view,
                task_id=task_id,
                run_id=run_id,
                occurrence=occurrence,
                reason=reason,
                rule_kind=rule.kind,
                session_id=str(plan.get("session_id") or ""),
            )
            ok, session_id, error = await self._dispatch_payload(payload)
            self._finish_run(task_id, run_id, ok, session_id, error)
            if not ok:
                failures.append(
                    {
                        "task_id": task_id,
                        "run_id": run_id,
                        "error": error,
                    }
                )
        return failures

    # -- delivery policy ----------------------------------------------------

    def build_payload(
        self,
        view: Mapping[str, Any],
        *,
        task_id: str,
        run_id: str = "",
        occurrence: datetime | None = None,
        reason: str = "manual",
        rule_kind: str = "",
        session_id: str | None = None,
        trigger: str = "timed",
    ) -> dict[str, Any]:
        """One delivery payload; shared by tick, run_now and direct goal cycles."""
        return {
            "task_id": task_id,
            "run_id": run_id,
            "name": view.get("name", ""),
            "description": view.get("description", ""),
            "action": view.get("action", ""),
            "message": _message_from_action(str(view.get("action", ""))),
            "tags": list(view.get("tags") or []),
            "trigger_type": view.get("trigger_type", ""),
            "trigger_kind": rule_kind or str(view.get("trigger_type") or ""),
            "trigger_args": dict(view.get("trigger_args") or {}),
            "scheduled_for": iso(occurrence) if occurrence is not None else "",
            "fired_at": iso(self._now()),
            "reason": reason,
            "trigger": trigger,
            "session_id": (
                str(session_id or "")
                or str(view.get("session_id") or "")
                or (goal_session_id(task_id) if is_goal_action(view.get("action")) else "")
            ),
            "task": dict(view),
        }

    def _handler_for(
        self, payload: Mapping[str, Any]
    ) -> Callable[[dict[str, Any]], Awaitable[Any]] | None:
        """Goal rows use the goal cycle; everything else uses the turn dispatch."""
        if is_goal_action(payload.get("action")) and self._goal_dispatch is not None:
            return self._goal_dispatch
        return self._dispatch

    async def dispatch(self, payload: Mapping[str, Any]) -> Any:
        """Route one schedule delivery through the single production policy.

        Timed ``tick`` deliveries, facade ``run_now`` (which forces one due
        occurrence through the same tick) and direct
        :meth:`run_goal_cycle` calls all arrive here, so a goal row always runs
        the execute → judge → continue loop and a plain row always runs one
        agent turn.
        """
        handler = self._handler_for(payload)
        if handler is None:
            raise ScheduleRuntimeError("dispatch 尚未接线，无法运行 tick")
        result = handler(dict(payload))
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def run_goal_cycle(
        self,
        task_id: str,
        *,
        trigger: str = "manual",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run a goal row's execute → judge → continue loop directly.

        This is the API the old ``run_drive._run_scheduled_goal`` call path
        delegates to: it resolves the row by id, builds the same payload a tick
        would build, and dispatches through the goal handler.  Schedule state is
        untouched (no run history entry) because the caller already owns that
        record — the facade's ``run_now`` remains the path that records history.
        """
        view = self.get(task_id)
        if view is None:
            raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
        if not is_goal_action(view.get("action")):
            raise ScheduleValidationError(f"schedule 不是 goal 行: {task_id}")
        if self._goal_dispatch is None:
            raise ScheduleRuntimeError("goal_dispatch 尚未接线，无法运行 goal cycle")
        payload = self.build_payload(
            view,
            task_id=task_id,
            run_id=uuid.uuid4().hex[:12],
            reason=trigger,
            trigger=trigger,
        )
        result = await self.dispatch(payload)
        if isinstance(result, Mapping):
            return dict(result)
        return {"ok": True, "task_id": task_id, "result": result}

    async def _dispatch_payload(self, payload: dict[str, Any]) -> tuple[bool, str, str]:
        if self._handler_for(payload) is None:
            raise ScheduleRuntimeError("dispatch 尚未接线，无法运行 tick")
        try:
            result = await self.dispatch(payload)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError, ImportError, AssertionError, ExceptionGroup) as exc:
            # a dispatch failure is run history, not a crash
            return False, "", f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]
        error = _failure_summary(result)
        return not error, _session_from_result(result), error

    def _finish_run(
        self,
        task_id: str,
        run_id: str,
        ok: bool,
        session_id: str,
        error: str,
    ) -> None:
        finished = self._now()

        def commit(state: dict[str, Any]) -> None:
            raw = state["tasks"].get(task_id)
            if raw is None:
                return
            record = normalize_schedule_record(raw, task_id=task_id)
            entry = next((item for item in record["runs"] if item["run_id"] == run_id), None)
            if entry is not None:
                entry["status"] = "ok" if ok else "error"
                entry["finished_at"] = iso(finished)
                started = _parse_state_instant(entry["started_at"])
                entry["duration_ms"] = (
                    max(0, int((finished - started).total_seconds() * 1000))
                    if started is not None
                    else 0
                )
                if session_id:
                    entry["session_id"] = session_id
                if not ok:
                    entry["error"] = error[:_MAX_ERROR_CHARS]
            record["last_run_at"] = iso(finished)
            record["updated_at"] = iso(finished)
            if record["inflight_run_id"] == run_id:
                record["inflight_run_id"] = ""

            try:
                rule, canonical_args = self._rule_for(record, now=finished)
                record["trigger_args"] = canonical_args
            except ScheduleValidationError:
                rule = None

            if ok:
                record["last_status"] = "ok"
                record["last_error"] = ""
                record["consecutive_failures"] = 0
                record["backoff_until"] = ""
                record["backoff_seconds"] = 0.0
                record["retry_pending"] = False
                if record["status"] == "active" and not record["terminal"] and rule is not None:
                    current_next = _parse_state_instant(record["next_run_at"])
                    candidate = rule.next_after(finished)
                    if candidate is None:
                        record["terminal"] = True
                        record["next_run_at"] = ""
                    elif current_next is None:
                        record["next_run_at"] = iso(candidate)
                    elif candidate > current_next:
                        record["next_run_at"] = iso(candidate)
            else:
                record["last_status"] = "error"
                record["last_error"] = error[:_MAX_ERROR_CHARS]
                record["consecutive_failures"] += 1
                backoff = self._backoff_seconds(record["consecutive_failures"])
                backoff_until = finished + timedelta(seconds=backoff)
                record["backoff_seconds"] = backoff
                record["backoff_until"] = iso(backoff_until)
                if record["status"] == "active" and not record["terminal"] and rule is not None:
                    record["retry_pending"] = True
                    record["next_run_at"] = iso(backoff_until)
                else:
                    record["retry_pending"] = False

            self._trim_history(record)
            state["tasks"][task_id] = record

        self._store.mutate(commit)


# ---------------------------------------------------------------------------
# Polling driver
# ---------------------------------------------------------------------------


async def drive_schedule_engine(
    engine: ScheduleEngine,
    *,
    poll_interval_seconds: float = 5.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Tick *engine* forever (or until *stop_event* is set).

    Production wires this as one asyncio task during server lifespan.  Tick
    failures are logged and retried; cancellation still propagates so the
    lifespan can stop the driver promptly.
    """
    interval = float(poll_interval_seconds)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("poll_interval_seconds 必须 > 0")
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        try:
            await engine.tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a bad task must not stop the driver
            log.exception("schedule engine tick failed")
        try:
            if stop_event is None:
                await asyncio.sleep(interval)
            else:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass


__all__ = [
    "CronRule",
    "DateRule",
    "IntervalRule",
    "RRuleRule",
    "RecurrenceRule",
    "ScheduleConflictError",
    "ScheduleEngine",
    "ScheduleError",
    "ScheduleNotFoundError",
    "ScheduleRuntimeError",
    "ScheduleStateError",
    "ScheduleValidationError",
    "build_rule",
    "drive_schedule_engine",
]
