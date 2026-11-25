"""压缩的三个保真点：tail 工具结果降级、pre-LLM 确定性删除、失败/冷却状态持久化。

* **tail 降级（:func:`demote_stale_tail_tool_results`）**：最近 6 轮之外的 tool 结果如果正文
  ≥1500 字符，压缩成一行“恢复桩”，否则工具组对齐下限会把几十 K 的工具输出一直留在窗口里，
  tail 预算形同虚设。只改 ``content``，tool_call_id / tool_name / 配对关系全部保留；桩自带
  标记，重复执行不会再降级（幂等）。
* **pre-LLM 确定性删除（:class:`CompactionGovernor` + :func:`run_prellm_pass`）**：可压缩中段
  低于阈值、且此前已经有失败 strike 时，不再花一次摘要模型调用，直接确定性删除较早消息。
* **持久状态（:class:`SessionDurability`）**：streak/strike/冷却/死线写回会话行的
  ``model_config`` JSON，进程重启或新实例重建后仍然生效，避免失败重试风暴。

持久化只走 SessionDB 的公开读写方法（``get_session_model_config_value`` /
``patch_session_model_config``），不改任何表结构。
"""

from __future__ import annotations

import copy
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "LEAN_TAIL_DEMOTE_MIN_CHARS",
    "LEAN_TAIL_KEEP_TOOL_ROUNDS",
    "MODEL_CONFIG_KEY",
    "PRELLM_SKIP_MIDDLE_FRACTION",
    "CompactionGovernor",
    "CompactionState",
    "DeterministicResult",
    "PreLlmOutcome",
    "SessionDurability",
    "SkipDecision",
    "demote_stale_tail_tool_results",
    "deterministic_drop",
    "should_demote_content",
    "is_demoted_stub",
    "load_governor",
    "run_prellm_pass",
]

LEAN_TAIL_KEEP_TOOL_ROUNDS = 6
LEAN_TAIL_DEMOTE_MIN_CHARS = 1_500
PRELLM_SKIP_MIDDLE_FRACTION = 0.10
DEFAULT_MAX_FAILURES = 3
DEFAULT_COOLDOWN_SECONDS = 300.0
DEFAULT_DEADLINE_SECONDS = 1_800.0
MODEL_CONFIG_KEY = "compaction_durable"

_DEMOTED_STUB_RE = re.compile(
    r"\[tool output demoted at compaction — [\d,]+ chars preserved in session history\.",
)
_RECOVERY_HINT = " Recover the original with session_search(session_id='{session}')."


def is_demoted_stub(content: str) -> bool:
    """内容已经是降级桩（幂等判定；允许桩后附带 session 恢复提示）。"""
    return isinstance(content, str) and _DEMOTED_STUB_RE.match(content) is not None


def _lean_recovery_stub(tool_name: str, content_len: int, session_id: str) -> str:
    hint = _RECOVERY_HINT.format(session=session_id) if session_id else ""
    return (
        f"[tool output demoted at compaction — {content_len:,} chars preserved in session history."
        f"{hint}]"
    )


def _calls(message: Mapping[str, Any]) -> list[Any]:
    return list(message.get("tool_calls") or message.get("toolCalls") or [])


def _call_id(message: Mapping[str, Any]) -> str:
    return str(message.get("tool_call_id") or message.get("toolCallId") or "")


def _calls_with_ids(messages: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """tool_call id → 该 assistant 消息的索引，用于“不要把配对拆开”的边界对齐。"""
    owner: dict[str, int] = {}
    for index, message in enumerate(messages):
        for call in _calls(message):
            if isinstance(call, Mapping):
                call_id = str(call.get("id") or "")
                if call_id:
                    owner[call_id] = index
    return owner


def demote_stale_tail_tool_results(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_tool_rounds: int = LEAN_TAIL_KEEP_TOOL_ROUNDS,
    min_chars: int = LEAN_TAIL_DEMOTE_MIN_CHARS,
    session_id: str = "",
    tail_start: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """把 tail 内“最近 ``keep_tool_rounds`` 轮之外”的长 tool 结果降级为一行恢复桩。

    返回 ``(新消息列表, 降级条数)``：未降级的行按原对象共享，降级的行是拷贝（只换
    ``content``），因此 tool_call/result 的 id 与顺序不变，重复调用幂等。
    """
    working = [dict(message) for message in messages]
    start = max(0, min(int(tail_start), len(working)))
    rounds_seen = 0
    protected: set[int] = set()
    previous = None
    for index in range(len(working) - 1, start - 1, -1):
        if working[index].get("role") != "tool":
            continue
        rounds_seen += previous is None or previous - index > 1
        previous = index
        if rounds_seen > keep_tool_rounds:
            break
        protected.add(index)
    demoted = 0
    for index in range(start, len(working)):
        message = working[index]
        content = message.get("content")
        if message.get("role") != "tool" or index in protected or not isinstance(content, str):
            continue
        if len(content) < max(1, int(min_chars)) or is_demoted_stub(content):
            continue
        message["content"] = _lean_recovery_stub(
            str(message.get("tool_name") or message.get("name") or ""), len(content), session_id,
        )
        demoted += 1
    return working, demoted


# ---------------------------------------------------------------------------
# Durable governor state
# ---------------------------------------------------------------------------

@dataclass
class CompactionState:
    """会话行里持久化的压缩失败状态。"""

    failures: int = 0
    strikes: int = 0
    cooldown_until: float = 0.0
    deadline: float = 0.0
    prellm_skips: int = 0
    last_failure_at: float = 0.0

    @classmethod
    def from_dict(cls, data: Any) -> CompactionState:
        if not isinstance(data, Mapping):
            return cls()
        def number(key: str) -> float:
            value = data.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0.0
            return float(value) if math.isfinite(float(value)) and float(value) >= 0 else 0.0
        return cls(
            failures=int(number("failures")),
            strikes=int(number("strikes")),
            cooldown_until=number("cooldown_until"),
            deadline=number("deadline"),
            prellm_skips=int(number("prellm_skips")),
            last_failure_at=number("last_failure_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "failures": self.failures,
            "strikes": self.strikes,
            "cooldown_until": self.cooldown_until,
            "deadline": self.deadline,
            "prellm_skips": self.prellm_skips,
            "last_failure_at": self.last_failure_at,
        }

    def reset(self) -> None:
        self.failures = 0
        self.strikes = 0
        self.cooldown_until = 0.0
        self.deadline = 0.0


class SessionDurability:
    """把状态读写到会话行 ``model_config`` 的 ``compaction_durable`` 键（公开 API）。"""

    def __init__(self, db: Any, session_id: str, *, key: str = MODEL_CONFIG_KEY) -> None:
        self.db = db
        self.session_id = session_id
        self.key = key

    def load(self) -> CompactionState:
        getter = getattr(self.db, "get_session_model_config_value", None)
        if not self.session_id or not callable(getter):
            return CompactionState()
        try:
            raw = getter(self.session_id, self.key, None)
        except Exception:  # noqa: BLE001 - 持久读取失败按“没有状态”处理
            return CompactionState()
        return CompactionState.from_dict(raw)

    def save(self, state: CompactionState) -> bool:
        setter = getattr(self.db, "patch_session_model_config", None)
        if not self.session_id or not callable(setter):
            return False
        try:
            setter(self.session_id, {self.key: state.to_dict()})
        except Exception:  # noqa: BLE001 - 持久写失败只影响下一次启动的抑制效果
            return False
        return True


@dataclass(frozen=True)
class SkipDecision:
    """pre-LLM 决策：是否跳过摘要模型、原因、是否走确定性删除。"""

    skip: bool
    reason: str = ""
    deterministic: bool = False


class CompactionGovernor:
    """压缩失败/冷却状态机；``clock`` 可注入以便测试时钟推进。"""

    def __init__(
        self,
        *,
        durability: SessionDurability | None = None,
        clock: Callable[[], float] = time.time,
        max_failures: int = DEFAULT_MAX_FAILURES,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
        skip_middle_fraction: float = PRELLM_SKIP_MIDDLE_FRACTION,
        state: CompactionState | None = None,
    ) -> None:
        self.durability = durability
        self.clock = clock
        self.max_failures = max(1, int(max_failures))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.deadline_seconds = max(0.0, float(deadline_seconds))
        self.skip_middle_fraction = max(0.0, float(skip_middle_fraction))
        self.state = state or CompactionState()

    def load(self) -> CompactionGovernor:
        """从持久层恢复状态（新进程/新实例重建后调用）；返回自身便于链式使用。"""
        if self.durability is not None:
            self.state = self.durability.load()
        return self

    def _now(self, now: float | None) -> float:
        return float(self.clock() if now is None else now)

    def _persist(self) -> None:
        if self.durability is not None:
            self.durability.save(self.state)

    def record_failure(self, now: float | None = None) -> CompactionState:
        """一次真正的摘要失败：strike/streak +1，进入冷却并登记一次探测死线。"""
        current = self._now(now)
        self.state.failures += 1
        self.state.strikes += 1
        self.state.last_failure_at = current
        self.state.cooldown_until = current + self.cooldown_seconds
        self.state.deadline = current + self.deadline_seconds
        self._persist()
        return self.state

    def record_success(self, now: float | None = None) -> CompactionState:
        """一次成功摘要：清零所有失败痕迹。"""
        self.state.reset()
        self._persist()
        return self.state

    def record_prellm_skip(self, now: float | None = None) -> CompactionState:
        self.state.prellm_skips += 1
        self._persist()
        return self.state

    def in_cooldown(self, now: float | None = None) -> bool:
        current = self._now(now)
        return self.state.cooldown_until > 0.0 and current < self.state.cooldown_until

    def probe_due(self, now: float | None = None) -> bool:
        """探测窗口是否已到（允许再试一次摘要模型）。"""
        current = self._now(now)
        return self.state.deadline > 0.0 and current >= self.state.deadline

    def should_skip_llm(
        self, middle_tokens: int, threshold_tokens: int, now: float | None = None,
    ) -> SkipDecision:
        """是否跳过摘要模型（确定性删除）：死线探测窗口优先，其次冷却、连续失败、strike。"""
        current = self._now(now)
        if self.probe_due(current):
            return SkipDecision(False)
        if self.state.failures >= self.max_failures:
            return SkipDecision(True, "circuit_breaker", True)
        if self.state.cooldown_until > current:
            return SkipDecision(True, "cooldown", True)
        if self.state.strikes >= 1 and 0 <= middle_tokens < (
            float(threshold_tokens) * self.skip_middle_fraction
        ):
            return SkipDecision(True, "failure_strike", True)
        return SkipDecision(False)


def load_governor(
    db: Any, session_id: str, **kwargs: Any,
) -> CompactionGovernor:
    """按会话行构造并加载 governor；没有 db/session 时返回纯内存实例。"""
    durability = SessionDurability(db, session_id) if db is not None and session_id else None
    return CompactionGovernor(durability=durability, **kwargs).load()


# ---------------------------------------------------------------------------
# Deterministic deletion (no summary model)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DeterministicResult:
    """确定性删除的结果。"""

    messages: list[dict[str, Any]] = field(default_factory=list)
    removed_messages: int = 0
    kept_recent_turns: int = 0
    estimated_tokens: int = 0
    marker: str = ""


def _estimate_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    return sum(
        8 + math.ceil(len(json.dumps(m, ensure_ascii=False, default=str).encode("utf-8")) / 3)
        for m in messages
    )


def deterministic_drop(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_recent_turns: int = 2,
    marker: str | None = "[Context pruning] 已按确定性规则删除较早消息（未调用摘要模型）。",
) -> DeterministicResult:
    """删除较早的可压缩中段，保留系统前缀与最近若干轮用户对话；不调用任何模型。

    工具配对不会被拆开：边界会前移到“其 tool 结果仍留在 tail”的 assistant 调用之前。
    """
    working = copy.deepcopy([dict(message) for message in messages])
    kept = max(0, int(keep_recent_turns))
    user_indices = [index for index, message in enumerate(working) if message.get("role") == "user"]
    if kept == 0 or len(user_indices) <= kept:
        return DeterministicResult(
            messages=working, removed_messages=0, kept_recent_turns=min(len(user_indices), kept),
            estimated_tokens=_estimate_tokens(working),
        )
    cut = user_indices[-kept]
    # 任何在 cut 之后仍有 tool 结果的 assistant 调用，都把它和它的调用一起留在 tail。
    for index in range(cut - 1, -1, -1):
        call_ids = {
            str(call.get("id") or "")
            for call in _calls(working[index]) if isinstance(call, Mapping)
        }
        if call_ids and any(
            message.get("role") == "tool" and _call_id(message) in call_ids
            for message in working[cut:]
        ):
            cut = index
            break
    tail = list(working[cut:])
    system_prefix = [message for message in working[:cut] if message.get("role") == "system"]
    dropped = len(working) - len(system_prefix) - len(tail)
    result = list(system_prefix)
    if marker and dropped > 0:
        result.append({"role": "system", "content": marker})
    result.extend(tail)
    tail_users = sum(1 for message in result if message.get("role") == "user")
    return DeterministicResult(
        messages=result, removed_messages=max(0, dropped),
        kept_recent_turns=min(tail_users, kept), estimated_tokens=_estimate_tokens(result),
        marker=marker or "",
    )


# ---------------------------------------------------------------------------
# Pre-LLM pass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PreLlmOutcome:
    """pre-LLM 处理结果：``summary`` 非空表示真的调了摘要模型。"""

    skipped: bool
    reason: str = ""
    deterministic: DeterministicResult | None = None
    summary: str | None = None


async def run_prellm_pass(
    messages: Sequence[Mapping[str, Any]],
    *,
    governor: CompactionGovernor,
    middle_tokens: int,
    threshold_tokens: int,
    summarize: Callable[[], Awaitable[str]] | None = None,
    keep_recent_turns: int = 2,
    now: float | None = None,
) -> PreLlmOutcome:
    """按 governor 决策：能确定性删除就不调摘要模型；否则（可选）调用 ``summarize``。"""
    decision = governor.should_skip_llm(middle_tokens, threshold_tokens, now)
    if decision.skip:
        governor.record_prellm_skip(now)
        dropped = deterministic_drop(messages, keep_recent_turns=keep_recent_turns)
        return PreLlmOutcome(True, decision.reason, dropped, None)
    if summarize is None:
        return PreLlmOutcome(False)
    summary = await summarize()
    if isinstance(summary, str) and summary.strip():
        governor.record_success(now)
        return PreLlmOutcome(False, "", None, summary)
    governor.record_failure(now)
    return PreLlmOutcome(False, "summary_empty", None, None)


def should_demote_content(content: Any, *, min_chars: int = LEAN_TAIL_DEMOTE_MIN_CHARS) -> bool:
    """单个 tool 结果是否满足降级条件（≥1500 字符且尚未降级）。"""
    return (
        isinstance(content, str)
        and len(content) >= max(1, int(min_chars))
        and not is_demoted_stub(content)
    )


