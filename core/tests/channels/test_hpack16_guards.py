"""HPACK-16 delivery guards: dead-target scope/TTL and bot-loop braking."""

from __future__ import annotations

import pytest

from atlas.channels.contract import MessageEvent, MessageType
from atlas.channels.delivery_guards import (
    REASON_CHAT_FORBIDDEN,
    REASON_THREAD_NOT_FOUND,
    SCOPE_CHAT,
    SCOPE_THREAD,
    BotLoopGuard,
    BotLoopSettings,
    DeadTargetTracker,
    DeliveryGuards,
    classify_delivery_error,
)

pytestmark = pytest.mark.unit


def make_event(
    *,
    channel: str = "telegram",
    chat_id: str = "chat-1",
    sender_id: str = "bot-peer",
    event_id: str = "e1",
    text: str = "hello",
    is_bot: bool = True,
    depth: int = 0,
    thread_id: str = "",
) -> MessageEvent:
    return MessageEvent(
        channel=channel,
        account="",
        event_id=event_id,
        chat_id=chat_id,
        sender_id=sender_id,
        kind=MessageType.TEXT,
        text=text,
        thread_id=thread_id,
        sender_is_bot=is_bot,
        bot_depth=depth,
    )


# -- DeadTargetTracker --------------------------------------------------------


def test_thread_not_found_kills_only_that_thread():
    tracker = DeadTargetTracker()
    assert tracker.record_thread_failure(
        "telegram", "chat-1", "thread-a", "Bad Request: message thread not found", now=100.0
    ) is True

    decision = tracker.is_dead("telegram", "chat-1", "thread-a", now=100.0)
    assert decision.dead is True
    assert decision.scope == SCOPE_THREAD
    assert decision.reason == REASON_THREAD_NOT_FOUND
    assert bool(decision) is True

    # Sibling threads and the chat itself stay alive.
    assert tracker.is_dead("telegram", "chat-1", "thread-b", now=100.0).dead is False
    assert tracker.is_dead("telegram", "chat-1", "", now=100.0).dead is False

    # A thread-scoped failure without a thread id must never be widened.
    assert tracker.record_thread_failure(
        "telegram", "chat-1", "", "thread not found", now=100.0
    ) is False
    assert tracker.is_dead("telegram", "chat-1", "", now=100.0).dead is False


def test_chat_forbidden_kills_every_thread_and_success_revives():
    tracker = DeadTargetTracker()
    assert tracker.record_chat_forbidden(
        "telegram", "chat-1", "Forbidden: bot was blocked by the user", now=100.0
    ) is True

    for thread_id in ("", "thread-a", "thread-b"):
        decision = tracker.is_dead("telegram", "chat-1", thread_id, now=100.0)
        assert decision.dead is True
        assert decision.scope == SCOPE_CHAT
        assert decision.reason == REASON_CHAT_FORBIDDEN

    # A successful send to one thread proves the chat is reachable: the chat
    # flag and that thread's flag both clear; unrelated thread flags were never set.
    assert tracker.record_success("telegram", "chat-1", "thread-a", now=110.0) == 1
    assert tracker.is_dead("telegram", "chat-1", "thread-b", now=110.0).dead is False

    # Thread flag + chat flag on the same thread: one success clears both.
    tracker.record_thread_failure("telegram", "chat-1", "thread-a", "thread not found", now=120.0)
    tracker.record_chat_forbidden("telegram", "chat-1", "forbidden", now=121.0)
    assert tracker.record_success("telegram", "chat-1", "thread-a", now=130.0) == 2
    assert tracker.is_dead("telegram", "chat-1", "thread-a", now=130.0).dead is False


def test_ttl_expires_flags_and_reads_do_not_raise():
    tracker = DeadTargetTracker(ttl_seconds=10.0)
    tracker.record_chat_forbidden("slack", "C1", "forbidden", now=100.0)
    assert tracker.is_dead("slack", "C1", now=105.0).dead is True
    assert tracker.is_dead("slack", "C1", now=111.0).dead is False
    tracker.record_chat_forbidden("slack", "C2", "forbidden", now=110.0)
    assert tracker.is_dead("slack", "C1", now=111.0).dead is False
    assert tracker.is_dead("slack", "C2", now=111.0).dead is True
    assert tracker.stats(now=111.0) == {"entries": 1, "chat": 1, "thread": 0}


def test_capacity_is_bounded_and_evicts_the_oldest():
    tracker = DeadTargetTracker(max_entries=2)
    tracker.record_chat_forbidden("telegram", "c1", "forbidden", now=100.0)
    tracker.record_chat_forbidden("telegram", "c2", "forbidden", now=101.0)
    tracker.record_chat_forbidden("telegram", "c3", "forbidden", now=102.0)
    assert tracker.stats(now=102.0)["entries"] == 2
    assert tracker.is_dead("telegram", "c1", now=102.0).dead is False  # evicted
    assert tracker.is_dead("telegram", "c2", now=102.0).dead is True
    assert tracker.is_dead("telegram", "c3", now=102.0).dead is True


def test_optional_sqlite_store_survives_restart(tmp_path):
    path = tmp_path / "dead_targets.sqlite"
    first = DeadTargetTracker(path=path, clock=lambda: 100.0)
    first.record_thread_failure("telegram", "chat-1", "thread-a", "thread not found", now=100.0)
    first.record_chat_forbidden("slack", "C9", "forbidden", now=100.0)
    first.close()

    assert path.exists()
    second = DeadTargetTracker(path=path, clock=lambda: 200.0)
    assert second.is_dead("telegram", "chat-1", "thread-a", now=200.0).scope == SCOPE_THREAD
    assert second.is_dead("slack", "C9", now=200.0).scope == SCOPE_CHAT
    second.close()

    # A success is persisted too: the flag does not come back after a restart.
    third = DeadTargetTracker(path=path, clock=lambda: 300.0)
    assert third.record_success("slack", "C9", now=300.0) == 1
    third.close()
    fourth = DeadTargetTracker(path=path, clock=lambda: 400.0)
    assert fourth.is_dead("slack", "C9", now=400.0).dead is False
    fourth.close()


def test_error_classification_never_widens_thread_failures():
    assert classify_delivery_error("Bad Request: message thread not found") == "thread_not_found"
    assert classify_delivery_error("topic deleted") == "thread_not_found"
    assert classify_delivery_error("Forbidden: bot was kicked from the group") == "chat_forbidden"
    assert classify_delivery_error("chat not found") == "chat_not_found"
    assert classify_delivery_error("connection timed out") == "retryable"
    assert classify_delivery_error("") == ""


def test_guards_facade_scopes_failures_and_revives():
    guards = DeliveryGuards()
    assert guards.record_send_failure(
        "telegram", "chat-1", "thread-a", "Bad Request: message thread not found", now=100.0
    ).scope == SCOPE_THREAD
    assert guards.is_dead_target("telegram", "chat-1", "thread-a", now=100.0).dead is True
    assert guards.is_dead_target("telegram", "chat-1", "thread-b", now=100.0).dead is False

    # Widen to chat only on a forbidden failure.
    assert guards.record_send_failure(
        "telegram", "chat-1", "thread-b", "Forbidden: bot was blocked", now=110.0
    ).scope == SCOPE_CHAT
    assert guards.is_dead_target("telegram", "chat-1", "thread-b", now=110.0).dead is True

    guards.record_send_success("telegram", "chat-1", "thread-b", now=120.0)
    assert guards.is_dead_target("telegram", "chat-1", "thread-a", now=120.0).dead is True
    assert guards.is_dead_target("telegram", "chat-1", "thread-b", now=120.0).dead is False

    # Transient errors record nothing.
    assert guards.record_send_failure(
        "slack", "C1", "", "connection timed out", now=130.0
    ).dead is False
    assert guards.is_dead_target("slack", "C1", now=130.0).dead is False
    guards.close()


# -- BotLoopGuard -------------------------------------------------------------


def _ping_pong_pair(guard: BotLoopGuard, chat_id: str, *, times: int, now: float = 1000.0):
    for index in range(times):
        guard.record_inbound(
            make_event(chat_id=chat_id, event_id=f"in-{index}"), now=now + index
        )
        guard.record_outbound(
            chat_id, "reply", {"peer_id": "bot-peer"}, now=now + index
        )


def test_depth_over_budget_trips_cooldown():
    guard = BotLoopGuard()
    deep = make_event(depth=5)  # max_bot_depth default 4
    assert guard.should_drop(deep, now=100.0) is True
    assert guard.blocked("telegram", "chat-1", now=100.0) is True

    shallow = make_event(depth=4)
    other = BotLoopGuard()
    assert other.should_drop(shallow, now=100.0) is False
    assert other.blocked("telegram", "chat-1", now=100.0) is False


def test_ping_pong_over_budget_trips_cooldown():
    settings = BotLoopSettings(max_ping_pong=6, window_seconds=60.0, cooldown_seconds=30.0)
    guard = BotLoopGuard(settings)

    _ping_pong_pair(guard, "chat-1", times=6)
    assert guard.should_drop(make_event(), now=1005.0) is False
    assert guard.blocked("telegram", "chat-1", now=1005.0) is False

    _ping_pong_pair(guard, "chat-2", times=6)
    guard.record_inbound(make_event(chat_id="chat-2", event_id="in-7"), now=1006.0)
    guard.record_outbound("chat-2", "reply", {"peer_id": "bot-peer"}, now=1006.0)
    assert guard.should_drop(make_event(chat_id="chat-2", event_id="in-8"), now=1006.0) is True
    assert guard.blocked("telegram", "chat-2", now=1006.0) is True
    assert guard.stats()["trips"] == 1


def test_human_message_resets_chain_and_cooldown():
    guard = BotLoopGuard(BotLoopSettings(cooldown_seconds=30.0))
    assert guard.should_drop(make_event(depth=99), now=100.0) is True
    assert guard.blocked("telegram", "chat-1", now=100.0) is True

    human = make_event(is_bot=False, sender_id="human-7", text="stop it")
    assert guard.record_inbound(human, now=101.0) == "human"
    assert guard.blocked("telegram", "chat-1", now=101.0) is False
    assert guard.should_drop(make_event(depth=0), now=101.0) is False


def test_commands_pass_through_even_during_cooldown():
    guard = BotLoopGuard()
    assert guard.should_drop(make_event(depth=9), now=100.0) is True
    assert guard.blocked("telegram", "chat-1", now=100.0) is True
    assert guard.should_drop(make_event(depth=9, text="/status"), now=101.0) is False
    assert guard.should_drop(make_event(depth=9, text="!reset"), now=101.0) is False
    assert guard.should_drop(make_event(depth=9, text="hello"), now=101.0) is True


def test_humans_never_dropped_and_disabled_guard_is_inert():
    guard = BotLoopGuard()
    assert guard.should_drop(make_event(is_bot=False, depth=99), now=100.0) is False
    disabled = BotLoopGuard(BotLoopSettings(enabled=False))
    assert disabled.should_drop(make_event(depth=99), now=100.0) is False
    assert disabled.record_inbound(make_event(depth=99), now=100.0) == "disabled"


def test_admit_suppresses_bot_but_allows_human_and_command():
    guard = BotLoopGuard()
    allowed, state = guard.admit(make_event(is_bot=False, text="hi"), now=100.0)
    assert (allowed, state) == (True, "human")

    allowed, state = guard.admit(make_event(depth=5), now=101.0)
    assert allowed is False
    assert state == "depth"

    allowed, state = guard.admit(make_event(depth=5, text="/status"), now=102.0)
    assert allowed is True


def test_state_is_bounded_by_max_tracked():
    guard = BotLoopGuard(BotLoopSettings(max_tracked=3))
    for index in range(10):
        guard.record_inbound(
            make_event(chat_id=f"chat-{index}", event_id=f"e-{index}"), now=100.0 + index
        )
    assert guard.stats(now=110.0)["tracked"] <= 3
    # The most recent conversation is the one that survived.
    assert guard.blocked("telegram", "chat-9", now=110.0) is False
    assert guard.stats(now=110.0)["tracked"] == 3
