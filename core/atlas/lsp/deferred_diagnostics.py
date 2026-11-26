"""写后 LSP 诊断的非阻塞队列：按会话排队，下次工具结果/用户轮交付。

``write_file`` / ``patch`` 曾经在写入路径上阻塞两次语言服务器往返（预写基线 + 写后裁决），
干净编辑也能等到超时。现在写入只负责把裁决交给本队列，由调用方在**下一次工具结果**或
**下一次用户轮**取走；TypeScript 风格的文件（.ts/.tsx/.js/... 等）优先同步快路径，只有超出
延迟预算的裁决才真正延迟。同一个文件的新编辑**接管**旧裁决（旧行被丢弃，seq 单调递增），
所以旧错误不会在新裁决之后又被念一遍。

一个裁决不能因为“这是本轮最后一个工具调用”就丢掉：仍在运行的检查按会话登记
（:meth:`DeferredDiagnostics.track_check`），本轮收尾时 :meth:`settle_for_agent` 有界等待
（asyncio 外壳同语义）并返回 ``delivered`` 与 ``still_pending``，绝无限等待。

全程线程安全：``Condition`` + 单调 seq；交付回调在锁外调用。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "FAST_PATH_BUDGET",
    "FAST_PATH_EXTENSIONS",
    "TURN_END_WAIT",
    "DeferredDiagnostics",
    "DeferredVerdict",
    "DeliveryPlan",
    "SettleResult",
    "format_verdict",
    "render_block",
]

logger = logging.getLogger("atlas.lsp.deferred_diagnostics")

TURN_END_WAIT = 5.0
MAX_SETTLE_TIMEOUT = 30.0
FAST_PATH_BUDGET = 0.08
FAST_PATH_EXTENSIONS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
})
_MAX_PER_SESSION = 32
_MAX_SESSIONS = 64
_MAX_RENDERED_DIAGNOSTICS = 20


class DeliveryPlan(str):
    """交付计划（``"inline"`` 快路径立即回报 / ``"deferred"`` 入队延迟交付）。"""


INLINE = DeliveryPlan("inline")
DEFERRED = DeliveryPlan("deferred")


@dataclass(frozen=True)
class DeferredVerdict:
    """一条待交付的写后裁决（按文件、按会话排队）。"""

    seq: int
    session: str
    path: str
    text: str
    diagnostics: tuple[dict[str, Any], ...] = ()
    server_id: str = ""
    fast_path: bool = False
    baseline_text: str | None = None
    created_at: float = 0.0
    superseded: int = 0


@dataclass(frozen=True)
class SettleResult:
    """收尾结算：本次交付的裁决 + 仍在运行的检查（按文件去重）。"""

    delivered: tuple[DeferredVerdict, ...] = ()
    still_pending: tuple[str, ...] = ()
    waited_seconds: float = 0.0
    timed_out: bool = False

    @property
    def complete(self) -> bool:
        return not self.still_pending


@dataclass(frozen=True)
class _CheckToken:
    session: str
    path: str


def _severity_label(severity: Any) -> str:
    return {1: "error", 2: "warning", 3: "info", 4: "hint"}.get(
        severity if isinstance(severity, int) else 1, "error",
    )


def _diagnostic_line(diagnostic: Any) -> str:
    if not isinstance(diagnostic, dict):
        return str(diagnostic)
    line = 0
    start = (diagnostic.get("range") or {}).get("start") if isinstance(
        diagnostic.get("range"), dict
    ) else None
    if isinstance(start, dict):
        line = int(start.get("line") or 0) + 1
    message = str(diagnostic.get("message") or "").strip() or "（无说明）"
    source = str(diagnostic.get("source") or "").strip()
    suffix = f" [{source}]" if source else ""
    return f"- 第 {line} 行 {_severity_label(diagnostic.get('severity'))}: {message}{suffix}"


def format_verdict(
    server_id: str,
    path: str,
    diagnostics: Sequence[Any],
    *,
    max_items: int = _MAX_RENDERED_DIAGNOSTICS,
) -> str:
    """把诊断列表格式化成延迟交付文本；空列表表示干净裁决（没有可交付内容 → ``""``）。"""
    items = [diagnostic for diagnostic in diagnostics if diagnostic is not None]
    if not items:
        return ""
    header = f"LSP 延迟诊断 · {server_id or 'lsp'} · {path}"
    lines = [header, *(_diagnostic_line(item) for item in items[: max(1, int(max_items))])]
    if len(items) > max_items:
        lines.append(f"- …另有 {len(items) - max_items} 条")
    return "\n".join(lines)


class DeferredDiagnostics:
    """线程安全的延迟裁决队列（按会话 → 按文件，seq 单调递增）。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_deliver: Callable[[str, tuple[DeferredVerdict, ...]], None] | None = None,
        fast_path_extensions: Iterable[str] = FAST_PATH_EXTENSIONS,
        fast_path_budget: float = FAST_PATH_BUDGET,
        max_per_session: int = _MAX_PER_SESSION,
        max_sessions: int = _MAX_SESSIONS,
    ) -> None:
        self._clock = clock
        self._on_deliver = on_deliver
        self._fast_extensions = frozenset(
            str(extension).casefold() for extension in fast_path_extensions
        )
        self._fast_budget = max(0.0, float(fast_path_budget))
        self._max_per_session = max(1, int(max_per_session))
        self._max_sessions = max(1, int(max_sessions))
        self._lock = threading.RLock()
        self._settled = threading.Condition(self._lock)
        self._queues: OrderedDict[str, OrderedDict[str, DeferredVerdict]] = OrderedDict()
        self._pending_checks: dict[str, set[_CheckToken]] = {}
        self._seq = 0
        self._superseded = 0

    # -- selection -----------------------------------------------------------

    def is_fast_path(self, path: str) -> bool:
        """TypeScript 风格文件走同步快路径优先（后缀判定）。"""
        return Path(str(path)).suffix.casefold() in self._fast_extensions

    def plan_delivery(self, path: str, elapsed: float | None = None) -> DeliveryPlan:
        """快路径且未超延迟预算 → inline；其余（含所有非 TS 文件）→ deferred。

        ``elapsed=None`` 表示调用方没测耗时：一律延迟交付，绝不静默丢掉一个裁决。
        """
        if (
            self.is_fast_path(path)
            and elapsed is not None
            and float(elapsed) <= self._fast_budget
        ):
            return INLINE
        return DEFERRED

    # -- enqueue -------------------------------------------------------------

    def enqueue(
        self,
        session: str,
        path: str,
        text: str,
        *,
        diagnostics: Sequence[dict[str, Any]] = (),
        server_id: str = "",
        baseline_text: str | None = None,
        elapsed: float | None = None,
    ) -> DeferredVerdict | None:
        """入队一条裁决；同文件旧裁决被丢弃（新编辑接管），seq 单调递增。

        快路径内完成的裁决不延迟：返回 None，调用方当次工具结果直接回报。
        """
        owner = str(session or "").strip()
        if not owner or not str(path or "").strip():
            return None
        if self.plan_delivery(path, elapsed) is INLINE:
            return None
        with self._settled:
            notes = self._queues.pop(owner, None) or OrderedDict()
            old = notes.pop(path, None)
            superseded = (old.superseded + 1) if old is not None else 0
            if old is not None:
                self._superseded += 1
            self._seq += 1
            verdict = DeferredVerdict(
                seq=self._seq,
                session=owner,
                path=str(path),
                text=str(text or ""),
                diagnostics=tuple(diagnostics or ()),
                server_id=str(server_id or ""),
                fast_path=self.is_fast_path(path),
                baseline_text=baseline_text,
                created_at=self._clock(),
                superseded=superseded,
            )
            notes[path] = verdict
            while len(notes) > self._max_per_session:
                notes.popitem(last=False)
            self._queues[owner] = notes
            while len(self._queues) > self._max_sessions:
                self._queues.popitem(last=False)
            self._settled.notify_all()
            return verdict

    def enqueue_verdict(
        self,
        session: str,
        path: str,
        diagnostics: Sequence[dict[str, Any]],
        *,
        server_id: str = "",
        baseline_text: str | None = None,
        elapsed: float | None = None,
    ) -> DeferredVerdict | None:
        """按诊断列表格式化后入队；干净裁决（空列表）不产生交付项。"""
        text = format_verdict(server_id, path, diagnostics)
        if not text:
            return None
        return self.enqueue(
            session, path, text, diagnostics=diagnostics, server_id=server_id,
            baseline_text=baseline_text, elapsed=elapsed,
        )

    # -- delivery ------------------------------------------------------------

    def pending(self, session: str) -> tuple[DeferredVerdict, ...]:
        """该会话尚未交付的裁决（按入队顺序；只读快照）。"""
        with self._lock:
            notes = self._queues.get(str(session or ""))
            return tuple(notes.values()) if notes else ()

    def deliver(self, session: str) -> tuple[DeferredVerdict, ...]:
        """取走并清空该会话的裁决（消费一次）；回调在锁外触发。"""
        with self._settled:
            delivered = self._pop_locked(str(session or ""))
            self._settled.notify_all()
        self._notify(session, delivered)
        return delivered

    deliver_for_tool_result = deliver

    def deliver_for_user_turn(self, session: str) -> tuple[DeferredVerdict, ...]:
        """用户轮开始前取走上一轮遗留的裁决（同 :meth:`deliver`）。"""
        return self.deliver(session)

    def _pop_locked(self, session: str) -> tuple[DeferredVerdict, ...]:
        notes = self._queues.pop(session, None)
        if not notes:
            return ()
        return tuple(notes.values())

    def _notify(self, session: str, delivered: tuple[DeferredVerdict, ...]) -> None:
        if not delivered or self._on_deliver is None:
            return
        try:
            self._on_deliver(str(session or ""), delivered)
        except Exception:  # noqa: BLE001 - 交付回调失败不能拖垮写入/收尾路径
            logger.debug("deferred diagnostics delivery callback failed", exc_info=True)

    # -- running checks / bounded settle ------------------------------------

    def track_check(self, session: str, path: str) -> _CheckToken:
        """登记一个仍在运行的检查；完成后把它交给 :meth:`settle_check`。"""
        token = _CheckToken(str(session or ""), str(path or ""))
        with self._settled:
            self._pending_checks.setdefault(token.session, set()).add(token)
        return token

    def settle_check(self, token: _CheckToken) -> None:
        """检查结束（裁决已入队或确认没有裁决）：注销并唤醒等待者。"""
        with self._settled:
            tokens = self._pending_checks.get(token.session)
            if tokens is not None:
                tokens.discard(token)
                if not tokens:
                    del self._pending_checks[token.session]
            self._settled.notify_all()

    def pending_paths(self, session: str) -> tuple[str, ...]:
        with self._lock:
            tokens = self._pending_checks.get(str(session or ""))
            return tuple(sorted({token.path for token in tokens})) if tokens else ()

    def settle_for_agent(self, session: str, timeout: float = TURN_END_WAIT) -> SettleResult:
        """本轮收尾：有界等待该会话的检查，返回已交付裁决 + 仍在运行的文件。"""
        owner = str(session or "")
        started = self._clock()
        budget = min(max(0.0, float(timeout)), MAX_SETTLE_TIMEOUT)
        with self._settled:
            if self._pending_checks.get(owner):
                self._settled.wait_for(lambda: not self._pending_checks.get(owner), budget)
            delivered = self._pop_locked(owner)
            still = tuple(sorted({
                token.path for token in self._pending_checks.get(owner, set())
            }))
            waited = max(0.0, self._clock() - started)
            timed_out = bool(still)
        self._notify(owner, delivered)
        return SettleResult(delivered, still, waited, timed_out)

    async def settle_for_agent_async(
        self, session: str, timeout: float = TURN_END_WAIT,
    ) -> SettleResult:
        """``settle_for_agent`` 的 asyncio 外壳：等待在工作线程里完成，仍是有界等待。"""
        return await asyncio.get_running_loop().run_in_executor(
            None, self.settle_for_agent, session, timeout,
        )

    # -- introspection / maintenance ----------------------------------------

    @property
    def superseded_count(self) -> int:
        with self._lock:
            return self._superseded

    def sessions(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._queues)

    def clear(self, session: str | None = None) -> int:
        """清空一个/全部会话的队列与运行中登记；返回清掉的裁决数。"""
        with self._settled:
            if session is not None:
                removed = len(self._queues.pop(str(session), ()))
                self._pending_checks.pop(str(session), None)
            else:
                removed = sum(len(notes) for notes in self._queues.values())
                self._queues.clear()
                self._pending_checks.clear()
            self._settled.notify_all()
            return removed


def render_block(verdicts: Sequence[DeferredVerdict]) -> str:
    """把多条裁决拼成交付块（中文标题；空输入 → ``""``）。"""
    if not verdicts:
        return ""
    return "\n\n".join(
        [f"写后延迟诊断（{len(verdicts)} 个文件）：", *(verdict.text for verdict in verdicts)],
    )
