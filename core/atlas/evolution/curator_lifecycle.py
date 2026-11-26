"""Curator 生命周期：闲置触发门、确定性 stale/consolidate/archive 迁移、cron 引用重写。

整理员（curator）不需要常驻定时器：只有用户闲置够久、且距上次运行超过 ``interval_hours``
才跑。跑起来先做**纯确定性**迁移——按最近真实活动时间把技能推进 active → stale →
consolidate → archived；置顶项与非 curator 管理的项一律不动；归档是“移动目录到 archive”，
**永不删除**。AI 整合（可选）只允许在调用方给出的候选集合内操作，计划里出现集合外的技能
名一律拒绝，杜绝任意写。技能合并/删除后，cron 里对它的引用由 :func:`rewrite_cron_records`
按词边界改写并报告计数。

调度状态落在 ``.curator_state.json``（原子写），进程重启后 ``last_run_at`` 仍然有效。
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_ARCHIVE_AFTER_DAYS",
    "DEFAULT_CONSOLIDATE_AFTER_DAYS",
    "DEFAULT_INTERVAL_HOURS",
    "DEFAULT_MIN_IDLE_HOURS",
    "DEFAULT_STALE_AFTER_DAYS",
    "STATE_FILENAME",
    "ConsolidationOutcome",
    "ConsolidationPlanEntry",
    "CronRewriteReport",
    "CuratorItem",
    "CuratorSettings",
    "LifecycleState",
    "TransitionAction",
    "apply_consolidation_plan",
    "apply_transitions",
    "consolidation_prompt",
    "load_state",
    "rewrite_cron_records",
    "rewrite_cron_refs",
    "save_state",
    "should_run_now",
    "state_path",
]

DEFAULT_INTERVAL_HOURS = 24.0 * 7
DEFAULT_MIN_IDLE_HOURS = 2.0
DEFAULT_STALE_AFTER_DAYS = 14.0
DEFAULT_CONSOLIDATE_AFTER_DAYS = 21.0
DEFAULT_ARCHIVE_AFTER_DAYS = 30.0
STATE_FILENAME = ".curator_state.json"
ARCHIVE_DIRNAME = ".archive"
_CJK = r"\u4e00-\u9fff"
_BOUNDARY_CHARS = rf"A-Za-z0-9_.\-{_CJK}"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _number(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


@dataclass(frozen=True)
class CuratorSettings:
    """整理员设置（``atlas.toml`` 的 ``[curator]`` 段映射而来）。"""

    enabled: bool = True
    paused: bool = False
    interval_hours: float = DEFAULT_INTERVAL_HOURS
    min_idle_hours: float = DEFAULT_MIN_IDLE_HOURS
    stale_after_days: float = DEFAULT_STALE_AFTER_DAYS
    consolidate_after_days: float = DEFAULT_CONSOLIDATE_AFTER_DAYS
    archive_after_days: float = DEFAULT_ARCHIVE_AFTER_DAYS
    archive_dir: Path | None = None
    last_run_at: datetime | None = None

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any] | None) -> CuratorSettings:
        """宽容读取配置：缺失/非法回退默认值，三段时间阈值强制递增。"""
        data = dict(mapping or {})
        stale = _number(data.get("stale_after_days"), DEFAULT_STALE_AFTER_DAYS)
        consolidate = max(stale, _number(
            data.get("consolidate_after_days"), DEFAULT_CONSOLIDATE_AFTER_DAYS,
        ))
        archive = max(consolidate, _number(
            data.get("archive_after_days"), DEFAULT_ARCHIVE_AFTER_DAYS,
        ))
        archive_dir = data.get("archive_dir")
        return cls(
            enabled=bool(data.get("enabled", True)),
            paused=bool(data.get("paused", False)),
            interval_hours=max(0.0, _number(data.get("interval_hours"), DEFAULT_INTERVAL_HOURS)),
            min_idle_hours=max(0.0, _number(data.get("min_idle_hours"), DEFAULT_MIN_IDLE_HOURS)),
            stale_after_days=max(0.0, stale),
            consolidate_after_days=max(0.0, consolidate),
            archive_after_days=max(0.0, archive),
            archive_dir=Path(str(archive_dir)) if archive_dir else None,
            last_run_at=_aware(data.get("last_run_at")),
        )


def should_run_now(
    now: datetime, last_activity: datetime | None, settings: CuratorSettings,
) -> bool:
    """闲置门 + 间隔门：已启用、未暂停、用户闲置够久、且距上次运行够久。

    第一次运行（``last_run_at is None``）返回 False：先播种时间戳，隔一个 interval 再动
    技能库，新装/刚升级不会在首个 tick 就改用户的库。边界值按“够久”计入（``>=``）。
    """
    if not settings.enabled or settings.paused:
        return False
    current = _aware(now) or datetime.now(UTC)
    activity = _aware(last_activity)
    if activity is not None:
        idle = timedelta(hours=settings.min_idle_hours)
        if current - activity < idle:
            return False
    last_run = _aware(settings.last_run_at)
    if last_run is None:
        return False
    return current - last_run >= timedelta(hours=settings.interval_hours)


@dataclass
class CuratorItem:
    """一个 curator 视野里的技能目录。"""

    name: str
    path: Path
    managed: bool = True
    pinned: bool = False
    state: str = "active"
    last_activity: datetime | None = None
    created_at: datetime | None = None
    merged_into: str | None = None


@dataclass(frozen=True)
class TransitionAction:
    """一次状态迁移（含归档移动结果）。"""

    action: str
    name: str
    from_state: str
    to_state: str
    moved_to: str | None = None
    error: str | None = None


def _anchor(item: CuratorItem, now: datetime) -> datetime:
    return _aware(item.last_activity) or _aware(item.created_at) or now


def _archive_target(item: CuratorItem, settings: CuratorSettings, now: datetime) -> Path:
    directory = settings.archive_dir or (item.path.parent / ARCHIVE_DIRNAME)
    safe_name = Path(item.name).name or item.path.name
    candidate = directory / safe_name
    if candidate.exists():
        candidate = directory / f"{safe_name}-{now.strftime('%Y%m%d%H%M%S')}"
    return candidate


def _archive(item: CuratorItem, settings: CuratorSettings, now: datetime) -> TransitionAction:
    target = _archive_target(item, settings, now)
    if not item.path.exists():
        return TransitionAction(
            "archive_missing", item.name, item.state, item.state, error="技能目录不存在",
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item.path), str(target))
    except OSError as exc:
        return TransitionAction(
            "archive_failed", item.name, item.state, item.state, error=str(exc),
        )
    previous = item.state
    item.state = "archived"
    return TransitionAction("archive", item.name, previous, "archived", moved_to=str(target))


def apply_transitions(
    items: Iterable[CuratorItem], now: datetime, settings: CuratorSettings,
) -> list[TransitionAction]:
    """按最近活动时间做确定性迁移；只动 curator 管理且未置顶的项，归档只移动不删除。"""
    current = _aware(now) or datetime.now(UTC)
    stale_cutoff = current - timedelta(days=settings.stale_after_days)
    consolidate_cutoff = current - timedelta(days=settings.consolidate_after_days)
    archive_cutoff = current - timedelta(days=settings.archive_after_days)
    actions: list[TransitionAction] = []
    for item in items:
        if not item.managed:
            actions.append(TransitionAction("skip_unmanaged", item.name, item.state, item.state))
            continue
        if item.pinned:
            actions.append(TransitionAction("skip_pinned", item.name, item.state, item.state))
            continue
        if item.state == "archived":
            continue
        anchor = _anchor(item, current)
        if anchor <= archive_cutoff:
            actions.append(_archive(item, settings, current))
        elif anchor <= consolidate_cutoff and item.state in {"active", "stale"}:
            previous = item.state
            item.state = "consolidate"
            actions.append(TransitionAction("consolidate", item.name, previous, "consolidate"))
        elif anchor <= stale_cutoff and item.state == "active":
            item.state = "stale"
            actions.append(TransitionAction("mark_stale", item.name, "active", "stale"))
        elif anchor > stale_cutoff and item.state in {"stale", "consolidate"}:
            previous = item.state
            item.state = "active"
            actions.append(TransitionAction("reactivate", item.name, previous, "active"))
    return actions


# ---------------------------------------------------------------------------
# Scheduler state (atomic)
# ---------------------------------------------------------------------------

@dataclass
class LifecycleState:
    """``.curator_state.json`` 的持久形状（只含调度与上次运行摘要）。"""

    last_run_at: str | None = None
    last_run_summary: str | None = None
    paused: bool = False
    run_count: int = 0
    counts: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> LifecycleState:
        source = dict(data or {})
        counts = source.get("counts")
        return cls(
            last_run_at=str(source["last_run_at"]) if source.get("last_run_at") else None,
            last_run_summary=(
                str(source["last_run_summary"]) if source.get("last_run_summary") else None
            ),
            paused=bool(source.get("paused", False)),
            run_count=int(source.get("run_count") or 0),
            counts={str(key): int(value) for key, value in counts.items()} if isinstance(
                counts, Mapping
            ) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_run_at": self.last_run_at,
            "last_run_summary": self.last_run_summary,
            "paused": self.paused,
            "run_count": self.run_count,
            "counts": dict(sorted(self.counts.items())),
        }

    def mark_run(self, now: datetime, summary: str = "") -> None:
        self.last_run_at = (_aware(now) or datetime.now(UTC)).isoformat()
        self.last_run_summary = summary or None
        self.run_count += 1


def state_path(skills_dir: str | Path) -> Path:
    return Path(skills_dir) / STATE_FILENAME


def load_state(path: str | Path) -> LifecycleState:
    """读取调度状态；缺失/损坏按默认值处理（整理员不能因状态文件坏掉而崩）。"""
    target = Path(path)
    try:
        return LifecycleState.from_dict(json.loads(target.read_text(encoding="utf-8-sig")))
    except FileNotFoundError:
        return LifecycleState()
    except (OSError, ValueError, TypeError):
        return LifecycleState()


def save_state(path: str | Path, state: LifecycleState) -> None:
    """原子写调度状态（``atlas.atomic_io``：临时文件 + fsync + replace）。"""
    from atlas import atomic_io

    target = Path(path)
    payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_io.atomic_write_text(target, payload, create_parents=True)


# ---------------------------------------------------------------------------
# Cron skill-reference rewrite
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CronRewriteReport:
    """cron 引用重写计数：改写了哪些名字、命中多少 token、动了多少条记录。"""

    rewrites: tuple[tuple[str, str | None], ...] = ()
    tokens: int = 0
    records_touched: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "rewrites": [{"from": old, "to": new} for old, new in self.rewrites],
            "tokens": self.tokens,
            "records_touched": self.records_touched,
        }


def _rename_pattern(name: str) -> re.Pattern[str]:
    """词边界匹配：``alpha`` 不命中 ``alphabet``；中文技能名可在中文句子里命中。"""
    return re.compile(
        rf"(?<![{_BOUNDARY_CHARS}]){re.escape(name)}(?![{_BOUNDARY_CHARS}])",
    )


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,，、;；])", r"\1", text)
    text = re.sub(r"([,，、;；])(?:\s*[,，、;；])+", r"\1", text)
    return text.strip(" \t,，、;；")


def rewrite_cron_refs(
    text: str, renames: Mapping[str, str | None],
) -> tuple[str, int]:
    """把 ``text`` 里的技能引用按 ``renames`` 改写；``None`` 表示该技能已删除，引用移除。"""
    updated = text or ""
    tokens = 0
    for old, new in renames.items():
        if not old:
            continue
        pattern = _rename_pattern(str(old))
        if new:
            updated, hits = pattern.subn(str(new), updated)
        else:
            updated, hits = pattern.subn("", updated)
        if hits:
            tokens += hits
            if not new:
                updated = _tidy(updated)
    return updated, tokens


def _rewrite_field(value: Any, renames: Mapping[str, str | None]) -> tuple[Any, int]:
    if isinstance(value, str):
        return rewrite_cron_refs(value, renames)
    if isinstance(value, list):
        tokens = 0
        out: list[Any] = []
        for entry in value:
            if isinstance(entry, str) and entry in renames:
                tokens += 1
                if renames[entry]:
                    out.append(renames[entry])
                continue
            if isinstance(entry, str):
                rewritten, hits = rewrite_cron_refs(entry, renames)
                tokens += hits
                out.append(rewritten)
            else:
                out.append(entry)
        # 删除引用后去掉重复项，保持原顺序。
        deduped = list(dict.fromkeys(item for item in out if item != ""))
        return deduped, tokens
    return value, 0


def rewrite_cron_records(
    records: Sequence[Mapping[str, Any]],
    renames: Mapping[str, str | None],
    *,
    fields: Sequence[str] = ("skill", "skills", "prompt", "command", "task", "message", "text"),
) -> tuple[list[dict[str, Any]], CronRewriteReport]:
    """按字段改写 cron 任务记录；返回新记录（不改入参）与计数报告。"""
    report_rewrites = tuple((str(old), new) for old, new in renames.items() if old)
    out: list[dict[str, Any]] = []
    total_tokens = 0
    touched = 0
    for record in records:
        updated = dict(record)
        record_tokens = 0
        for name in fields:
            if name not in updated:
                continue
            rewritten, hits = _rewrite_field(updated[name], renames)
            if hits:
                updated[name] = rewritten
                record_tokens += hits
        if record_tokens:
            touched += 1
            total_tokens += record_tokens
        out.append(updated)
    return out, CronRewriteReport(report_rewrites, total_tokens, touched)


# ---------------------------------------------------------------------------
# AI consolidation hook (candidate-set-bounded)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ConsolidationPlanEntry:
    """模型给出的单条整合计划：``merge`` / ``archive`` / ``patch``。"""

    action: str
    name: str
    into: str | None = None


@dataclass(frozen=True)
class ConsolidationOutcome:
    accepted: tuple[TransitionAction, ...] = ()
    rejected: tuple[tuple[str, str], ...] = ()


_ALLOWED_PLAN_ACTIONS = frozenset({"merge", "archive", "patch"})


def consolidation_prompt(candidates: Sequence[CuratorItem]) -> str:
    """AI 整合提示：候选集合就是全部允许触达的名字，明确禁止删除。"""
    names = ", ".join(sorted({item.name for item in candidates})) or "（无候选）"
    return (
        "你是技能库整理员。只能处理下列候选技能，不得提及或改动任何其它技能：\n"
        f"{names}\n\n"
        "允许的动作只有 merge（并入另一个候选）、archive（移动到归档目录）、patch（就地修补）。"
        "绝不删除任何技能。输出 JSON 数组，每项形如 "
        '{"action": "...", "name": "...", "into": "..."}。'
    )


def apply_consolidation_plan(
    plan: Iterable[ConsolidationPlanEntry],
    candidates: Sequence[CuratorItem],
    *,
    now: datetime,
    settings: CuratorSettings,
) -> ConsolidationOutcome:
    """只执行候选集合内的整合计划；集合外的名字/目标一律拒绝（不写任何文件）。"""
    by_name = {item.name: item for item in candidates}
    accepted: list[TransitionAction] = []
    rejected: list[tuple[str, str]] = []
    current = _aware(now) or datetime.now(UTC)
    for entry in plan:
        if entry.name not in by_name:
            rejected.append((entry.name, "unknown_candidate"))
            continue
        if entry.action not in _ALLOWED_PLAN_ACTIONS:
            rejected.append((entry.name, f"unsupported_action:{entry.action}"))
            continue
        item = by_name[entry.name]
        if item.pinned:
            rejected.append((entry.name, "pinned"))
            continue
        if entry.action == "merge":
            if not entry.into or entry.into not in by_name or entry.into == entry.name:
                rejected.append((entry.name, "merge_target_not_a_candidate"))
                continue
            previous = item.state
            item.state = "merged"
            item.merged_into = entry.into
            accepted.append(
                TransitionAction("merge", item.name, previous, "merged", moved_to=entry.into),
            )
        elif entry.action == "archive":
            accepted.append(_archive(item, settings, current))
        else:
            accepted.append(TransitionAction("patch", item.name, item.state, item.state))
    return ConsolidationOutcome(tuple(accepted), tuple(rejected))
