"""Channel-side human-in-the-loop gate (HPACK-23 / E-22).

A channel-originated run that asks a question used to wait forever: the run
emitted ``input.required`` into an event stream nobody on the chat could answer.
:class:`ClarifyGate` delivers the question to the chat (native card first, then a
numbered plain-text prompt), routes the **next** message from that chat back as
the answer, and always converges: a bounded timeout, an explicit cancel, or an
immediate :class:`ChannelQuestionUnavailable` when the channel has no surface.

The same gate serves plan approval and workspace trust, so every human decision
has one timeout/cancel/fallback contract.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_PENDING = 256
ANSWERED_TTL_SECONDS = 600.0
#: Agreed sentinel returns (never a bare empty string, which could be a real answer).
TIMEOUT = "timeout"
CANCELLED = "cancelled"
APPROVE = "approve"
DENY = "deny"

_APPROVALS = frozenset({"批准", "同意", "approve", "approved", "yes", "y", "1", "true"})
_DENIALS = frozenset({"拒绝", "否", "deny", "denied", "reject", "no", "n", "2", "false"})


class ChannelQuestionUnavailable(RuntimeError):
    """No chat surface can carry the question; fail fast instead of hanging."""


@dataclass(slots=True)
class PendingQuestion:
    """One outstanding question awaiting the chat's next message."""

    event_id: str
    question: str
    options: list[str]
    route: tuple[str, str, str, str]
    created_at: float
    expires_at: float
    future: asyncio.Future[str] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ClarifyAnswer:
    """A routed reply: ``answer`` is the option text or the free-form text."""

    event_id: str
    answer: str
    index: int | None = None
    option: str = ""
    duplicate: bool = False


def numbered_prompt(question: str, options: list[str], *, details: Mapping[str, Any] | None = None) -> str:
    """Plain-text fallback: numbered options plus how to reply."""
    lines = [str(question or "").strip()]
    if details:
        rendered = json.dumps(dict(details), ensure_ascii=False, indent=2)
        lines.append(f"详情：{rendered}" if len(rendered) <= 2_000 else "详情见任务记录。")
    if options:
        lines.append("")
        lines.extend(f"{index}. {option}" for index, option in enumerate(options, start=1))
        lines.append("")
        lines.append("请回复序号或直接输入你的答案。")
    else:
        lines.append("")
        lines.append("请直接回复你的答案。")
    return "\n".join(lines).strip()


def _route_matches(pending_route: tuple[str, str, str, str],
                   event_route: tuple[str, str, str, str]) -> bool:
    """Match a pending route; an empty pending component is a wildcard.

    The gate often knows the chat but not the account label the adapter will
    stamp on the reply, so empty components must not block the answer.
    """
    return all(not want or want == got
               for want, got in zip(pending_route, event_route))


class ClarifyGate:
    """Bounded, cancellable, fallback-aware human question gate."""

    def __init__(
        self,
        *,
        send_card: Callable[..., Any] | None = None,
        send_text: Callable[..., Any] | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_pending: int = DEFAULT_MAX_PENDING,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send_card = send_card
        self._send_text = send_text
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self.max_pending = max(1, int(max_pending))
        self._clock = clock
        self._pending: dict[str, PendingQuestion] = {}
        self._answered: dict[str, float] = {}
        self._auto_sequence = 0

    # -- surfaces ---------------------------------------------------------------

    def has_surface(self, *, send_card=None, send_text=None) -> bool:
        return any(surface is not None for surface in (
            send_card, send_text, self._send_card, self._send_text))

    async def _call_card(self, surface: Callable[..., Any], question: str,
                         options: list[str], details: Mapping[str, Any] | None,
                         event_id: str) -> bool:
        try:
            result = surface(question, options, dict(details or {}))
        except TypeError:
            try:
                result = surface({"event_id": event_id, "question": question,
                                  "options": options, "details": dict(details or {})})
            except TypeError:
                result = surface(question)
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            result = await result
        return result is not False

    async def _call_text(self, surface: Callable[..., Any], text: str, event_id: str) -> None:
        try:
            result = surface(text)
        except TypeError:
            result = surface({"event_id": event_id, "text": text})
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            await result

    # -- asking -----------------------------------------------------------------

    async def ask(
        self,
        *,
        event_id: str,
        question: str,
        options: list[str] | tuple[str, ...] | None = None,
        details: Mapping[str, Any] | None = None,
        send_card: Callable[..., Any] | None = None,
        send_text: Callable[..., Any] | None = None,
        timeout_seconds: float | None = None,
        now: float | None = None,
        cancel_event: asyncio.Event | None = None,
        channel: str = "",
        account: str = "",
        chat_id: str = "",
        thread_id: str = "",
    ) -> str:
        """Send the question and wait for one answer (``TIMEOUT``/``CANCELLED``).

        Raises :class:`ChannelQuestionUnavailable` when no surface exists or both
        the structured card and its plain-text fallback fail to deliver.
        """
        key = str(event_id or "").strip()
        if not key:
            raise ValueError("clarify event_id is required")
        option_list = [str(item) for item in (options or [])]
        card = send_card if send_card is not None else self._send_card
        text = send_text if send_text is not None else self._send_text
        if card is None and text is None:
            raise ChannelQuestionUnavailable(
                f"no channel surface for clarify question {key}")
        delivered = False
        if card is not None:
            try:
                delivered = await self._call_card(
                    card, str(question or ""), option_list, details, key)
            except Exception:
                logger.info("clarify card send failed; falling back to text", exc_info=True)
                delivered = False
        if not delivered:
            if text is None:
                raise ChannelQuestionUnavailable(
                    f"clarify card failed and no text fallback for {key}")
            try:
                await self._call_text(
                    text, numbered_prompt(str(question or ""), option_list, details=details), key)
            except Exception as exc:
                raise ChannelQuestionUnavailable(
                    f"clarify prompt could not be delivered for {key}") from exc
        pending = self.register_pending(
            key,
            str(question or ""),
            option_list,
            timeout_seconds=timeout_seconds if timeout_seconds is not None
            else self.timeout_seconds,
            now=now,
            channel=channel,
            account=account,
            chat_id=chat_id,
            thread_id=thread_id,
        )
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        pending.future = future
        timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        timeout = max(0.0, float(timeout))
        try:
            if cancel_event is None:
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout)
                except TimeoutError:
                    return TIMEOUT
            cancel_wait = asyncio.create_task(cancel_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {future, cancel_wait}, timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED)
            finally:
                cancel_wait.cancel()
                await asyncio.gather(cancel_wait, return_exceptions=True)
            if future in done and not future.cancelled():
                return future.result()
            if cancel_wait in done:
                return CANCELLED
            return TIMEOUT
        finally:
            self._pending.pop(key, None)
            if future.done() and not future.cancelled():
                # Mark a stored exception as observed so the loop does not warn.
                future.exception()

    # -- pending registry -------------------------------------------------------

    def register_pending(
        self,
        event_id: str,
        question: str,
        options: list[str] | tuple[str, ...] | None = None,
        *,
        timeout_seconds: float | None = None,
        now: float | None = None,
        channel: str = "",
        account: str = "",
        chat_id: str = "",
        thread_id: str = "",
    ) -> PendingQuestion:
        """Register ``event_id`` as the question the chat's next reply answers."""
        key = str(event_id or "").strip()
        if not key:
            raise ValueError("clarify event_id is required")
        current = self._clock() if now is None else float(now)
        self._prune(current)
        existing = self._pending.get(key)
        if existing is not None:
            return existing
        if len(self._pending) >= self.max_pending:
            oldest = min(self._pending.values(), key=lambda item: item.created_at)
            self._pending.pop(oldest.event_id, None)
        timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        pending = PendingQuestion(
            event_id=key,
            question=str(question or ""),
            options=[str(item) for item in (options or [])],
            route=(str(channel), str(account), str(chat_id), str(thread_id or "")),
            created_at=current,
            expires_at=current + max(0.0, float(timeout)),
        )
        self._pending[key] = pending
        return pending

    def pending(self, event_id: str | None = None) -> Any:
        if event_id is not None:
            return self._pending.get(str(event_id))
        return dict(self._pending) or None

    def cancel(self, event_id: str | None = None) -> int:
        """Cancel one/all pending questions; their waiters return ``CANCELLED``."""
        keys = [str(event_id)] if event_id is not None else list(self._pending)
        cancelled = 0
        for key in keys:
            pending = self._pending.pop(key, None)
            if pending is None:
                continue
            cancelled += 1
            if pending.future is not None and not pending.future.done():
                pending.future.set_result(CANCELLED)
        return cancelled

    def handle_reply(self, event: Any) -> ClarifyAnswer | None:
        """Route a channel message as the answer to this route's pending question.

        Returns ``None`` when nothing matches, the question expired, or the same
        answer was already consumed (duplicates never resolve twice).
        """
        current = self._clock()
        self._prune(current)
        route = (
            str(getattr(event, "channel", "")),
            str(getattr(event, "account", "")),
            str(getattr(event, "chat_id", "")),
            str(getattr(event, "thread_id", "") or ""),
        )
        candidates = [
            pending for pending in self._pending.values()
            if _route_matches(pending.route, route)
        ]
        if not candidates:
            routeless = [
                pending for pending in self._pending.values()
                if not any(pending.route)
            ]
            candidates = routeless if len(routeless) == 1 else []
        if not candidates:
            return None
        pending = max(candidates, key=lambda item: item.created_at)
        text = str(getattr(event, "text", "") or "").strip()
        if not text:
            return None
        answer_text, index, option = self._interpret(text, pending.options)
        answer = ClarifyAnswer(
            event_id=pending.event_id, answer=answer_text, index=index, option=option)
        self._pending.pop(pending.event_id, None)
        self._answered[pending.event_id] = current
        if pending.future is not None and not pending.future.done():
            pending.future.set_result(answer_text)
        return answer

    @staticmethod
    def _interpret(text: str, options: list[str]) -> tuple[str, int | None, str]:
        stripped = text.strip()
        if options and stripped.isdigit():
            index = int(stripped)
            if 1 <= index <= len(options):
                option = options[index - 1]
                return option, index, option
        return stripped, None, ""

    # -- plan / trust reuse -----------------------------------------------------

    async def ask_plan(self, plan: Mapping[str, Any] | str, **kwargs: Any) -> str:
        """``approve`` / ``deny`` / ``TIMEOUT`` / ``CANCELLED`` for a plan."""
        details = plan if isinstance(plan, Mapping) else {"plan": str(plan)}
        answer = await self.ask(
            event_id=str(kwargs.pop("event_id", "") or self._next_id("plan")),
            question="是否批准以下计划继续执行？",
            options=["批准", "拒绝"],
            details=details,
            **kwargs,
        )
        return self._decision(answer)

    async def ask_trust(self, request: Mapping[str, Any] | str, **kwargs: Any) -> str:
        """``approve`` / ``deny`` / ``TIMEOUT`` / ``CANCELLED`` for workspace trust."""
        details = request if isinstance(request, Mapping) else {"request": str(request)}
        answer = await self.ask(
            event_id=str(kwargs.pop("event_id", "") or self._next_id("trust")),
            question="是否信任该工作区并允许执行？",
            options=["批准", "拒绝"],
            details=details,
            **kwargs,
        )
        return self._decision(answer)

    def _next_id(self, prefix: str) -> str:
        self._auto_sequence += 1
        return f"{prefix}:{self._auto_sequence}"

    @staticmethod
    def _decision(answer: str) -> str:
        if answer in (TIMEOUT, CANCELLED):
            return answer
        normalized = str(answer or "").strip().lower()
        if normalized in _APPROVALS:
            return APPROVE
        if normalized in _DENIALS:
            return DENY
        # A free-form reply is neither "approved" nor "denied": deny by default
        # (never widen trust/permissions on an unexpected answer).
        return DENY

    # -- internals --------------------------------------------------------------

    def _prune(self, now: float) -> None:
        for key in [key for key, pending in self._pending.items() if pending.expires_at <= now]:
            pending = self._pending.pop(key, None)
            if pending is not None and pending.future is not None and not pending.future.done():
                pending.future.set_result(TIMEOUT)
        self._answered = {
            key: stamp for key, stamp in self._answered.items()
            if now - stamp <= ANSWERED_TTL_SECONDS
        }
        while len(self._answered) > self.max_pending:
            self._answered.pop(next(iter(self._answered)))


__all__ = [
    "APPROVE",
    "CANCELLED",
    "ChannelQuestionUnavailable",
    "ClarifyAnswer",
    "ClarifyGate",
    "DEFAULT_TIMEOUT_SECONDS",
    "DENY",
    "PendingQuestion",
    "TIMEOUT",
    "numbered_prompt",
]