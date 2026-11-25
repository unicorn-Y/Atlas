"""HPACK-23 / E-22 — clarify gate: card fallback, bounded wait, answer routing."""

from __future__ import annotations

import asyncio

import pytest

from atlas.channels.clarify_gate import (
    APPROVE,
    CANCELLED,
    DENY,
    TIMEOUT,
    ChannelQuestionUnavailable,
    ClarifyGate,
    numbered_prompt,
)
from atlas.channels.contract import MessageEvent

pytestmark = pytest.mark.unit


def _event(text: str, *, chat: str = "c1", channel: str = "telegram",
           account: str = "acct", thread: str = "") -> MessageEvent:
    return MessageEvent(
        channel=channel,
        account=account,
        event_id=f"reply:{text}",
        chat_id=chat,
        sender_id="u1",
        text=text,
        thread_id=thread,
    )


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true in time")
        await asyncio.sleep(0.01)


def test_numbered_prompt_lists_every_option() -> None:
    text = numbered_prompt("部署到哪里？", ["预发", "生产"], details={"risk": "low"})
    assert "1. 预发" in text and "2. 生产" in text
    assert "回复序号" in text and "risk" in text


@pytest.mark.asyncio
async def test_card_failure_falls_back_to_numbered_text_and_routes_the_answer() -> None:
    sent: list[str] = []

    async def bad_card(*_args):
        raise RuntimeError("card rendering unsupported")

    async def send_text(text: str) -> None:
        sent.append(text)

    gate = ClarifyGate(send_card=bad_card, send_text=send_text)
    task = asyncio.create_task(gate.ask(
        event_id="q1",
        question="部署到哪个环境？",
        options=["预发", "生产"],
        channel="telegram",
        chat_id="c1",
        timeout_seconds=5.0,
    ))
    await _wait_until(lambda: bool(sent))
    assert "1. 预发" in sent[0] and "2. 生产" in sent[0]
    answer = gate.handle_reply(_event("2"))
    assert answer is not None and answer.answer == "生产" and answer.index == 2
    assert await task == "生产"


@pytest.mark.asyncio
async def test_plain_text_question_accepts_free_form_answer() -> None:
    gate = ClarifyGate(send_text=lambda _text: None)
    task = asyncio.create_task(gate.ask(
        event_id="q-free", question="还有什么要补充的？", channel="telegram", chat_id="c1",
        timeout_seconds=5.0))
    await asyncio.sleep(0)
    answer = gate.handle_reply(_event("补充说明"))
    assert answer is not None and answer.answer == "补充说明" and answer.index is None
    assert await task == "补充说明"


@pytest.mark.asyncio
async def test_timeout_converges_and_clears_pending() -> None:
    gate = ClarifyGate(send_text=lambda _text: None, timeout_seconds=0.02)
    result = await gate.ask(event_id="q-timeout", question="继续吗？",
                            options=["是", "否"], channel="telegram", chat_id="c1")
    assert result == TIMEOUT
    assert gate.pending("q-timeout") is None


@pytest.mark.asyncio
async def test_cancel_event_returns_immediately() -> None:
    cancel = asyncio.Event()
    cancel.set()
    gate = ClarifyGate(send_text=lambda _text: None, timeout_seconds=60)
    result = await gate.ask(event_id="q-cancel", question="继续吗？",
                            cancel_event=cancel, channel="telegram", chat_id="c1")
    assert result == CANCELLED


@pytest.mark.asyncio
async def test_cancel_api_resolves_the_waiter() -> None:
    gate = ClarifyGate(send_text=lambda _text: None, timeout_seconds=60)
    task = asyncio.create_task(gate.ask(
        event_id="q-cancel-api", question="继续吗？", channel="telegram", chat_id="c1",
        timeout_seconds=5.0))
    await asyncio.sleep(0)
    assert gate.cancel("q-cancel-api") == 1
    assert await task == CANCELLED


@pytest.mark.asyncio
async def test_no_surface_fails_fast() -> None:
    gate = ClarifyGate()
    with pytest.raises(ChannelQuestionUnavailable):
        await asyncio.wait_for(
            gate.ask(event_id="q-none", question="有人吗？"), timeout=0.5)


@pytest.mark.asyncio
async def test_both_surfaces_failing_fails_fast() -> None:
    async def bad_card(*_args):
        raise RuntimeError("no card")

    async def bad_text(_text):
        raise RuntimeError("no text")

    gate = ClarifyGate(send_card=bad_card, send_text=bad_text)
    with pytest.raises(ChannelQuestionUnavailable):
        await asyncio.wait_for(
            gate.ask(event_id="q-fail", question="有人吗？"), timeout=0.5)


def test_duplicate_and_expired_answers_are_rejected() -> None:
    clock = {"now": 100.0}
    gate = ClarifyGate(clock=lambda: clock["now"])
    gate.register_pending("q-dup", "选一个", ["A", "B"], now=100.0, timeout_seconds=10.0,
                          channel="telegram", chat_id="c1")
    first = gate.handle_reply(_event("1"))
    assert first is not None and first.answer == "A"
    assert gate.handle_reply(_event("2")) is None, "a consumed question must not resolve twice"

    gate.register_pending("q-exp", "选一个", ["A"], now=100.0, timeout_seconds=5.0,
                          channel="telegram", chat_id="c1")
    clock["now"] = 200.0
    assert gate.handle_reply(_event("1")) is None


def test_replies_are_routed_per_chat() -> None:
    gate = ClarifyGate(clock=lambda: 0.0)
    gate.register_pending("q-chat", "选一个", ["A", "B"], now=0.0,
                          channel="telegram", chat_id="c1")
    assert gate.handle_reply(_event("1", chat="c2")) is None
    answer = gate.handle_reply(_event("1", chat="c1"))
    assert answer is not None and answer.answer == "A"


@pytest.mark.asyncio
async def test_plan_and_trust_reuse_the_gate() -> None:
    sent: list[str] = []
    gate = ClarifyGate(send_text=lambda text: sent.append(text), clock=lambda: 0.0)

    plan_task = asyncio.create_task(gate.ask_plan(
        {"goal": "重构网关", "steps": ["a", "b"]},
        event_id="plan-1", channel="telegram", chat_id="c1", timeout_seconds=5.0))
    await _wait_until(lambda: bool(sent))
    assert "是否批准" in sent[0]
    gate.handle_reply(_event("批准"))
    assert await plan_task == APPROVE

    sent.clear()
    numeric_task = asyncio.create_task(gate.ask_plan(
        {"goal": "refactor"}, event_id="plan-2", channel="telegram", chat_id="c1",
        timeout_seconds=5.0))
    await _wait_until(lambda: bool(sent))
    gate.handle_reply(_event("1"))
    assert await numeric_task == APPROVE

    sent.clear()
    free_task = asyncio.create_task(gate.ask_plan(
        {"goal": "refactor"}, event_id="plan-3", channel="telegram", chat_id="c1",
        timeout_seconds=5.0))
    await _wait_until(lambda: bool(sent))
    gate.handle_reply(_event("我再想想"))
    assert await free_task == DENY, "an unexpected answer must never widen approval"

    sent.clear()
    trust_task = asyncio.create_task(gate.ask_trust(
        {"workspace": "C:/repo"}, event_id="trust-1", channel="telegram", chat_id="c1",
        timeout_seconds=5.0))
    await _wait_until(lambda: bool(sent))
    assert "信任" in sent[0]
    gate.handle_reply(_event("2"))
    assert await trust_task == DENY

    sent.clear()
    timeout_task = asyncio.create_task(gate.ask_trust(
        {"workspace": "C:/repo"}, event_id="trust-2", channel="telegram", chat_id="c1",
        timeout_seconds=0.02))
    assert await timeout_task == TIMEOUT