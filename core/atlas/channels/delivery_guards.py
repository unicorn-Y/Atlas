"""Outbound delivery guards: dead-target tracking and bot-to-bot loop braking.

Two independent safety filters sit in front of (and after) every channel send:

* :class:`DeadTargetTracker` — remembers targets that are *permanently*
  unreachable so a dead chat/topic is not hammered with retries. The scope is
  deliberately strict: a ``thread not found`` / deleted-topic failure kills
  **only that thread** and never the sibling threads of the same chat, while a
  ``forbidden`` (bot kicked/blocked) failure kills the **whole chat**. Flags
  expire after a TTL (default 24h) and a later successful send revives the
  target immediately. State is bounded (LRU cap) and optionally persisted to an
  injected SQLite file so it survives a restart (and is trivially rebuildable
  in memory if the file is unreadable).

* :class:`BotLoopGuard` — brakes a bot-to-bot ping-pong loop. It tracks the
  bot-to-bot depth (``MessageEvent.bot_depth``) plus the number of mutual
  replies with one peer inside a sliding window. Exceeding either budget trips
  a cooldown; during the cooldown every non-command bot message of that
  conversation is dropped while a human message resets the state.

:class:`DeliveryGuards` is the small facade the gateway pump needs (2–3 lines:
ask :meth:`DeliveryGuards.is_dead_target` before sending, report the result
afterwards with :meth:`record_send_success` / :meth:`record_send_failure`).
This module deliberately imports nothing from :mod:`atlas.channels`:
``channels/__init__.py`` imports *it*, and the reverse edge would be a cycle.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEAD_TARGET_TTL_SECONDS = 24 * 60 * 60.0
DEAD_TARGET_MAX_ENTRIES = 2048
BOT_LOOP_MAX_BOT_DEPTH = 4
BOT_LOOP_MAX_PING_PONG = 6
BOT_LOOP_WINDOW_SECONDS = 60.0
BOT_LOOP_COOLDOWN_SECONDS = 300.0
BOT_LOOP_MAX_TRACKED = 1024

SCOPE_CHAT = "chat"
SCOPE_THREAD = "thread"

REASON_THREAD_NOT_FOUND = "thread_not_found"
REASON_CHAT_FORBIDDEN = "chat_forbidden"
REASON_CHAT_NOT_FOUND = "chat_not_found"


# -- error classification ----------------------------------------------------


_THREAD_BROKEN_MARKERS = (
    "thread not found",
    "message thread not found",
    "topic not found",
    "forum topic",
    "unknown thread",
    "thread_id_invalid",
    "message_thread_not_found",
    "thread deleted",
)
_CHAT_GONE_MARKERS = (
    "chat not found",
    "user not found",
    "peer not found",
    "deactivated",
    "unknown chat",
    "chat_not_found",
)
_CHAT_FORBIDDEN_MARKERS = (
    "forbidden",
    "bot was blocked",
    "blocked by the user",
    "kicked",
    "not a member",
    "not enough rights",
    "no rights",
    "permission denied",
    "unauthorized",
    "403",
)
_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "connection",
    "temporarily",
    "try again",
    "too many requests",
    "rate limit",
    "429",
    "500",
    "502",
    "503",
    "504",
)


def classify_delivery_error(error: str) -> str:
    """Best-effort disposition of an adapter send error.

    Returns ``"thread_not_found"``, ``"chat_forbidden"``, ``"chat_not_found"``,
    ``"retryable"`` or ``""`` (unknown — callers must keep retrying normally).
    Thread-level *not found* is recognized **before** the chat-level rules so a
    deleted forum topic can never be mistaken for a dead chat.
    """
    text = str(error or "").strip().casefold()
    if not text:
        return ""
    if any(marker in text for marker in _THREAD_BROKEN_MARKERS):
        return "thread_not_found"
    if ("thread" in text or "topic" in text) and (
        "not found" in text or "invalid" in text or "deleted" in text
    ):
        return "thread_not_found"
    if any(marker in text for marker in _CHAT_GONE_MARKERS):
        return "chat_not_found"
    if any(marker in text for marker in _CHAT_FORBIDDEN_MARKERS):
        return "chat_forbidden"
    if "not found" in text:
        # Chat-level "not found" without any thread qualifier: the whole target
        # is gone. (The thread-specific shapes above were already handled.)
        return "chat_not_found"
    if any(marker in text for marker in _TRANSIENT_MARKERS):
        return "retryable"
    return ""


@dataclass(frozen=True, slots=True)
class GuardDecision:
    """Whether a target is dead, why, and at which scope."""

    dead: bool
    reason: str = ""
    scope: str = ""

    @property
    def is_dead(self) -> bool:
        return self.dead

    def __bool__(self) -> bool:
        return self.dead


# -- dead targets -------------------------------------------------------------


@dataclass(slots=True)
class _DeadEntry:
    channel: str
    chat_id: str
    thread_id: str
    scope: str
    reason: str
    error: str
    marked_at: float


class DeadTargetTracker:
    """Thread/chats confirmed unreachable, with TTL, LRU cap and optional SQLite state."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEAD_TARGET_TTL_SECONDS,
        max_entries: int = DEAD_TARGET_MAX_ENTRIES,
        path: str | os.PathLike[str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str, str], _DeadEntry] = {}
        self._db: sqlite3.Connection | None = None
        if path is not None:
            self._open_store(str(path))

    # -- persistence ----------------------------------------------------------

    def _open_store(self, path: str) -> None:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            with self._db:
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS dead_targets ("
                    " channel TEXT NOT NULL, chat_id TEXT NOT NULL,"
                    " thread_id TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL,"
                    " reason TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',"
                    " marked_at REAL NOT NULL,"
                    " PRIMARY KEY(channel, chat_id, thread_id))"
                )
            self._load_locked()
        except (OSError, sqlite3.Error) as exc:  # degrade to in-memory only
            logger.debug("dead_targets: store %s unavailable (%s); memory-only", path, exc)
            self._db = None

    def _load_locked(self) -> None:
        if self._db is None:
            return
        now = self._clock()
        try:
            rows = self._db.execute(
                "SELECT channel, chat_id, thread_id, scope, reason, error, marked_at"
                " FROM dead_targets ORDER BY marked_at"
            ).fetchall()
        except sqlite3.Error:
            return
        for channel, chat_id, thread_id, scope, reason, error, marked_at in rows:
            if now - float(marked_at) >= self._ttl:
                self._delete_locked(str(channel), str(chat_id), str(thread_id))
                continue
            key = (str(channel), str(chat_id), str(thread_id))
            self._entries[key] = _DeadEntry(
                channel=str(channel),
                chat_id=str(chat_id),
                thread_id=str(thread_id),
                scope=str(scope),
                reason=str(reason),
                error=str(error),
                marked_at=float(marked_at),
            )
        self._trim_locked()

    def _delete_locked(self, channel: str, chat_id: str, thread_id: str) -> None:
        if self._db is None:
            return
        try:
            with self._db:
                self._db.execute(
                    "DELETE FROM dead_targets WHERE channel=? AND chat_id=? AND thread_id=?",
                    (channel, chat_id, thread_id),
                )
        except sqlite3.Error:
            pass

    def _persist_locked(self, entry: _DeadEntry) -> None:
        if self._db is None:
            return
        try:
            with self._db:
                self._db.execute(
                    "INSERT INTO dead_targets"
                    "(channel, chat_id, thread_id, scope, reason, error, marked_at)"
                    " VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(channel, chat_id, thread_id) DO UPDATE SET"
                    " scope=excluded.scope, reason=excluded.reason, error=excluded.error,"
                    " marked_at=excluded.marked_at",
                    (
                        entry.channel,
                        entry.chat_id,
                        entry.thread_id,
                        entry.scope,
                        entry.reason,
                        entry.error,
                        entry.marked_at,
                    ),
                )
        except sqlite3.Error:
            pass

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                finally:
                    self._db = None

    # -- keys -----------------------------------------------------------------

    @staticmethod
    def _key(channel: str, chat_id: str, thread_id: str = "") -> tuple[str, str, str]:
        return (
            str(channel or "").strip().casefold(),
            str(chat_id or "").strip(),
            str(thread_id or "").strip(),
        )

    # -- writing --------------------------------------------------------------

    def _record(
        self,
        channel: str,
        chat_id: str,
        thread_id: str,
        scope: str,
        reason: str,
        error: str,
        now: float,
    ) -> bool:
        key = self._key(channel, chat_id, thread_id)
        if not key[0] or not key[1]:
            return False
        entry = _DeadEntry(
            channel=key[0],
            chat_id=key[1],
            thread_id=key[2],
            scope=scope,
            reason=str(reason or "")[:200],
            error=str(error or "")[:500],
            marked_at=float(now),
        )
        with self._lock:
            self._prune_locked(now)
            existed = key in self._entries
            self._entries[key] = entry
            self._persist_locked(entry)
            self._trim_locked()
        if not existed:
            logger.info(
                "dead_targets: %s %s:%s%s marked unreachable (%s)",
                scope,
                key[0],
                key[1],
                f"/{key[2]}" if key[2] else "",
                reason or "no reason given",
            )
        return not existed

    def record_thread_failure(
        self,
        channel: str,
        chat_id: str,
        thread_id: str,
        error: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Mark **only** one thread dead (e.g. deleted topic / thread not found)."""
        if not str(thread_id or "").strip():
            # A thread-scoped failure without a thread id must never be widened
            # to the whole chat — refuse instead of guessing.
            return False
        now = self._clock() if now is None else now
        return self._record(
            channel,
            chat_id,
            thread_id,
            SCOPE_THREAD,
            REASON_THREAD_NOT_FOUND,
            error,
            now,
        )

    def record_chat_forbidden(
        self, channel: str, chat_id: str, error: str, *, now: float | None = None
    ) -> bool:
        """Mark the whole chat dead (bot blocked / kicked / permission refused)."""
        now = self._clock() if now is None else now
        return self._record(
            channel, chat_id, "", SCOPE_CHAT, REASON_CHAT_FORBIDDEN, error, now
        )

    def record_chat_not_found(
        self, channel: str, chat_id: str, error: str, *, now: float | None = None
    ) -> bool:
        """Mark the whole chat dead (chat/user deactivated or deleted)."""
        now = self._clock() if now is None else now
        return self._record(
            channel, chat_id, "", SCOPE_CHAT, REASON_CHAT_NOT_FOUND, error, now
        )

    def record_success(
        self, channel: str, chat_id: str, thread_id: str = "", *, now: float | None = None
    ) -> int:
        """A send succeeded: clear the chat flag and (when given) that thread flag.

        Returns the number of flags removed (0 = nothing was dead).
        """
        now = self._clock() if now is None else now
        removed = 0
        keys = [self._key(channel, chat_id, "")]
        if str(thread_id or "").strip():
            keys.append(self._key(channel, chat_id, thread_id))
        with self._lock:
            for key in keys:
                entry = self._entries.pop(key, None)
                if entry is not None:
                    removed += 1
                    self._delete_locked(*key)
                    logger.info(
                        "dead_targets: cleared %s %s:%s%s (send succeeded again)",
                        entry.scope,
                        entry.channel,
                        entry.chat_id,
                        f"/{entry.thread_id}" if entry.thread_id else "",
                    )
        return removed

    # -- reading --------------------------------------------------------------

    def _prune_locked(self, now: float) -> None:
        expired = [
            key
            for key, entry in self._entries.items()
            if now - entry.marked_at >= self._ttl
        ]
        for key in expired:
            self._entries.pop(key, None)
            self._delete_locked(*key)

    def _trim_locked(self) -> None:
        while len(self._entries) > self._max_entries:
            oldest_key = min(
                self._entries, key=lambda key: self._entries[key].marked_at
            )
            self._entries.pop(oldest_key, None)
            self._delete_locked(*oldest_key)

    def is_dead(
        self,
        channel: str,
        chat_id: str,
        thread_id: str = "",
        *,
        now: float | None = None,
    ) -> GuardDecision:
        """A thread flag wins over a chat flag; both expire with the TTL."""
        now = self._clock() if now is None else now
        with self._lock:
            self._prune_locked(now)
            if str(thread_id or "").strip():
                entry = self._entries.get(self._key(channel, chat_id, thread_id))
                if entry is not None:
                    return GuardDecision(True, entry.reason, SCOPE_THREAD)
            entry = self._entries.get(self._key(channel, chat_id, ""))
            if entry is not None:
                return GuardDecision(True, entry.reason, SCOPE_CHAT)
        return GuardDecision(False)

    def entries(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Read-only snapshot, expired flags excluded (diagnostics/tests)."""
        now = self._clock() if now is None else now
        with self._lock:
            self._prune_locked(now)
            return [
                {
                    "channel": entry.channel,
                    "chat_id": entry.chat_id,
                    "thread_id": entry.thread_id,
                    "scope": entry.scope,
                    "reason": entry.reason,
                    "error": entry.error,
                    "marked_at": entry.marked_at,
                }
                for entry in self._entries.values()
            ]

    def stats(self, *, now: float | None = None) -> dict[str, int]:
        entries = self.entries(now=now)
        return {
            "entries": len(entries),
            "chat": sum(1 for entry in entries if entry["scope"] == SCOPE_CHAT),
            "thread": sum(1 for entry in entries if entry["scope"] == SCOPE_THREAD),
        }


# -- bot loop guard -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BotLoopSettings:
    enabled: bool = True
    max_bot_depth: int = BOT_LOOP_MAX_BOT_DEPTH
    max_ping_pong: int = BOT_LOOP_MAX_PING_PONG
    window_seconds: float = BOT_LOOP_WINDOW_SECONDS
    cooldown_seconds: float = BOT_LOOP_COOLDOWN_SECONDS
    max_tracked: int = BOT_LOOP_MAX_TRACKED


#: Backwards-friendly alias for the settings type.
BotLoopGuardSettings = BotLoopSettings


def _is_command(text: str) -> bool:
    stripped = str(text or "").lstrip()
    return stripped.startswith(("/", "!"))


@dataclass(slots=True)
class _Conversation:
    inbound: deque[tuple[float, str]] = field(default_factory=deque)
    outbound: deque[tuple[float, str]] = field(default_factory=deque)
    cooldown_until: float = 0.0
    last_seen: float = 0.0
    trips: int = 0


class BotLoopGuard:
    """Sliding-window bot exchange budget with cooldown; thread-safe and bounded."""

    def __init__(
        self,
        settings: BotLoopSettings | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings or BotLoopSettings()
        self._clock = clock
        self._lock = threading.RLock()
        self._conversations: OrderedDict[tuple[str, str], _Conversation] = OrderedDict()
        self._total_trips = 0
        self._last_sweep = 0.0

    @property
    def settings(self) -> BotLoopSettings:
        return self._settings

    @staticmethod
    def _key(channel: str, chat_id: str) -> tuple[str, str]:
        return (str(channel or "").strip().casefold(), str(chat_id or "").strip())

    def _prune_deque(
        self, queue: deque[tuple[float, str]], now: float
    ) -> None:
        cutoff = now - self._settings.window_seconds
        while queue and queue[0][0] <= cutoff:
            queue.popleft()

    def _conversation_locked(
        self, channel: str, chat_id: str, now: float
    ) -> _Conversation | None:
        key = self._key(channel, chat_id)
        conversation = self._conversations.get(key)
        if conversation is not None:
            self._conversations.move_to_end(key)
            return conversation
        if not key[0] or not key[1]:
            return None
        if len(self._conversations) >= max(1, self._settings.max_tracked):
            self._conversations.popitem(last=False)
        conversation = _Conversation(last_seen=now)
        self._conversations[key] = conversation
        return conversation

    @staticmethod
    def _count_peer(queue: deque[tuple[float, str]], peer: str) -> int:
        if not peer:
            return len(queue)
        return sum(1 for _, item_peer in queue if item_peer == peer)

    def _exchanges_locked(self, conversation: _Conversation, peer: str, now: float) -> int:
        self._prune_deque(conversation.inbound, now)
        self._prune_deque(conversation.outbound, now)
        return min(
            self._count_peer(conversation.inbound, peer),
            self._count_peer(conversation.outbound, peer),
        )

    def _trip_locked(
        self,
        key: tuple[str, str],
        conversation: _Conversation,
        now: float,
        reason: str,
    ) -> None:
        conversation.cooldown_until = now + max(0.0, self._settings.cooldown_seconds)
        conversation.trips += 1
        conversation.inbound.clear()
        conversation.outbound.clear()
        self._total_trips += 1
        logger.warning(
            "bot loop guard tripped (%s:%s): %s; suppressing non-command bot messages"
            " for %.0fs",
            key[0] or "?",
            key[1] or "?",
            reason,
            self._settings.cooldown_seconds,
        )

    def _sweep_locked(self, now: float) -> None:
        if now - self._last_sweep < max(1.0, self._settings.window_seconds):
            return
        self._last_sweep = now
        idle_after = max(self._settings.window_seconds, self._settings.cooldown_seconds) * 2
        for key in [
            key
            for key, conversation in self._conversations.items()
            if now - conversation.last_seen > idle_after
            and conversation.cooldown_until <= now
        ]:
            self._conversations.pop(key, None)

    def record_inbound(self, event: Any, *, now: float | None = None) -> str:
        """Account one inbound event; returns the guard state.

        States: ``disabled``, ``human`` (chain reset), ``ok``, ``cooldown``
        (suppressed while braking), ``depth`` / ``ping_pong`` (this message
        tripped the brake).
        """
        settings = self._settings
        if not settings.enabled:
            return "disabled"
        now = self._clock() if now is None else now
        channel = str(getattr(event, "channel", "") or "")
        chat_id = str(getattr(event, "chat_id", "") or "")
        key = self._key(channel, chat_id)
        if not getattr(event, "sender_is_bot", False):
            with self._lock:
                self._conversations.pop(key, None)
            return "human"
        peer = str(getattr(event, "sender_id", "") or "")
        with self._lock:
            self._sweep_locked(now)
            conversation = self._conversation_locked(channel, chat_id, now)
            if conversation is None:
                return "ok"
            conversation.last_seen = now
            self._prune_deque(conversation.inbound, now)
            if conversation.cooldown_until > now:
                return "cooldown"
            conversation.inbound.append((now, peer))
            depth = int(getattr(event, "bot_depth", 0) or 0)
            if depth > settings.max_bot_depth:
                self._trip_locked(
                    key,
                    conversation,
                    now,
                    f"bot depth {depth} > {settings.max_bot_depth}",
                )
                return "depth"
            exchanges = self._exchanges_locked(conversation, peer, now)
            if exchanges > settings.max_ping_pong:
                self._trip_locked(
                    key,
                    conversation,
                    now,
                    f"ping-pong {exchanges} > {settings.max_ping_pong}",
                )
                return "ping_pong"
        return "ok"

    def record_outbound(
        self,
        chat_id: str,
        content: str,
        meta: Mapping[str, Any] | None = None,
        *,
        channel: str = "",
        peer_id: str = "",
        now: float | None = None,
    ) -> None:
        """Account one outbound bot reply so mutual replies can be counted."""
        if not self._settings.enabled:
            return
        meta = dict(meta or {})
        channel = channel or str(meta.get("channel", "") or "")
        peer = peer_id or str(
            meta.get("peer_id")
            or meta.get("sender_id")
            or meta.get("recipient_id")
            or ""
        )
        now = self._clock() if now is None else now
        with self._lock:
            if not channel:
                # The 3-argument contract has no channel; adopt the single
                # existing conversation for this chat instead of forking state.
                normalized_chat = str(chat_id or "").strip()
                matches = [
                    key for key in self._conversations if key[1] == normalized_chat
                ]
                if len(matches) == 1:
                    channel = matches[0][0]
            conversation = self._conversation_locked(channel, chat_id, now)
            if conversation is None:
                return
            conversation.last_seen = now
            self._prune_deque(conversation.outbound, now)
            conversation.outbound.append((now, peer))
            # Hard per-conversation bound: two windows of events is plenty.
            cap = max(8, self._settings.max_ping_pong * 4)
            while len(conversation.outbound) > cap:
                conversation.outbound.popleft()

    def should_drop(self, event: Any, *, now: float | None = None) -> bool:
        """True when this inbound message must be suppressed.

        Humans are never dropped, commands (``/…``, ``!…``) pass through even
        during a cooldown, and an over-budget bot message both reports ``True``
        and arms the cooldown for the rest of the conversation.
        """
        settings = self._settings
        if not settings.enabled:
            return False
        if not getattr(event, "sender_is_bot", False):
            return False
        if _is_command(getattr(event, "text", "")):
            return False
        now = self._clock() if now is None else now
        channel = str(getattr(event, "channel", "") or "")
        chat_id = str(getattr(event, "chat_id", "") or "")
        key = self._key(channel, chat_id)
        peer = str(getattr(event, "sender_id", "") or "")
        with self._lock:
            conversation = self._conversations.get(key)
            if conversation is not None and conversation.cooldown_until > now:
                return True
            depth = int(getattr(event, "bot_depth", 0) or 0)
            if depth > settings.max_bot_depth:
                conversation = self._conversation_locked(channel, chat_id, now)
                if conversation is not None:
                    self._trip_locked(
                        key, conversation, now, f"bot depth {depth} > {settings.max_bot_depth}"
                    )
                return True
            if conversation is None:
                return False
            exchanges = self._exchanges_locked(conversation, peer, now)
            if exchanges > settings.max_ping_pong:
                self._trip_locked(
                    key,
                    conversation,
                    now,
                    f"ping-pong {exchanges} > {settings.max_ping_pong}",
                )
                return True
        return False

    def admit(self, event: Any, *, now: float | None = None) -> tuple[bool, str]:
        """Record + decide in one call; ``(allowed, state)``."""
        now = self._clock() if now is None else now
        state = self.record_inbound(event, now=now)
        if not getattr(event, "sender_is_bot", False):
            return True, state
        if _is_command(getattr(event, "text", "")):
            return True, state
        if state in {"depth", "ping_pong", "cooldown"}:
            return False, state
        if self.should_drop(event, now=now):
            return False, "cooldown"
        return True, state

    def blocked(self, channel: str, chat_id: str, *, now: float | None = None) -> bool:
        """Read-only cooldown check (no state is created)."""
        now = self._clock() if now is None else now
        with self._lock:
            conversation = self._conversations.get(self._key(channel, chat_id))
            return bool(conversation and conversation.cooldown_until > now)

    def stats(self, *, now: float | None = None) -> dict[str, int]:
        with self._lock:
            return {
                "tracked": len(self._conversations),
                "trips": self._total_trips,
                "cooling": sum(
                    1
                    for conversation in self._conversations.values()
                    if conversation.cooldown_until > (now if now is not None else self._clock())
                ),
            }


# -- facade -------------------------------------------------------------------


class DeliveryGuards:
    """Facade combining dead-target tracking and the bot-loop guard.

    The gateway pump only needs: :meth:`is_dead_target` before a send,
    :meth:`record_send_success` / :meth:`record_send_failure` after it, and
    :meth:`should_drop_inbound` in the inbound admission path.
    """

    def __init__(
        self,
        *,
        dead_targets: DeadTargetTracker | None = None,
        bot_loop: BotLoopGuard | None = None,
    ) -> None:
        self.dead_targets = dead_targets or DeadTargetTracker()
        self.bot_loop = bot_loop or BotLoopGuard()

    @classmethod
    def from_paths(
        cls,
        *,
        dead_targets_path: str | os.PathLike[str] | None = None,
        bot_loop: BotLoopGuard | None = None,
        ttl_seconds: float = DEAD_TARGET_TTL_SECONDS,
        max_entries: int = DEAD_TARGET_MAX_ENTRIES,
    ) -> DeliveryGuards:
        """Build with an optional persistent dead-target store."""
        return cls(
            dead_targets=DeadTargetTracker(
                ttl_seconds=ttl_seconds,
                max_entries=max_entries,
                path=dead_targets_path,
            ),
            bot_loop=bot_loop or BotLoopGuard(),
        )

    def is_dead_target(
        self,
        channel: str,
        chat_id: str,
        thread_id: str = "",
        *,
        now: float | None = None,
    ) -> GuardDecision:
        return self.dead_targets.is_dead(channel, chat_id, thread_id, now=now)

    def record_send_success(
        self,
        channel: str,
        chat_id: str,
        thread_id: str = "",
        *,
        now: float | None = None,
    ) -> int:
        return self.dead_targets.record_success(channel, chat_id, thread_id, now=now)

    def record_send_failure(
        self,
        channel: str,
        chat_id: str,
        thread_id: str,
        error: str,
        *,
        now: float | None = None,
    ) -> GuardDecision:
        """Classify *error* and record its precise scope; returns the verdict.

        ``thread_not_found`` without a thread id is ignored (never widened to
        the chat); transient errors are not recorded at all.
        """
        kind = classify_delivery_error(error)
        if kind == "thread_not_found" and str(thread_id or "").strip():
            self.dead_targets.record_thread_failure(
                channel, chat_id, thread_id, error, now=now
            )
        elif kind == "chat_forbidden":
            self.dead_targets.record_chat_forbidden(channel, chat_id, error, now=now)
        elif kind == "chat_not_found":
            self.dead_targets.record_chat_not_found(channel, chat_id, error, now=now)
        return self.dead_targets.is_dead(channel, chat_id, thread_id, now=now)

    def should_drop_inbound(self, event: Any, *, now: float | None = None) -> bool:
        return self.bot_loop.should_drop(event, now=now)

    def admit_inbound(self, event: Any, *, now: float | None = None) -> tuple[bool, str]:
        return self.bot_loop.admit(event, now=now)

    def record_outbound(
        self,
        chat_id: str,
        content: str,
        meta: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.bot_loop.record_outbound(chat_id, content, meta, **kwargs)

    def stats(self, *, now: float | None = None) -> dict[str, Any]:
        return {
            "dead_targets": self.dead_targets.stats(now=now),
            "bot_loop": self.bot_loop.stats(now=now),
        }

    def close(self) -> None:
        self.dead_targets.close()


__all__ = [
    "DEAD_TARGET_TTL_SECONDS",
    "DEAD_TARGET_MAX_ENTRIES",
    "BOT_LOOP_MAX_BOT_DEPTH",
    "BOT_LOOP_MAX_PING_PONG",
    "BOT_LOOP_WINDOW_SECONDS",
    "BOT_LOOP_COOLDOWN_SECONDS",
    "BOT_LOOP_MAX_TRACKED",
    "SCOPE_CHAT",
    "SCOPE_THREAD",
    "REASON_THREAD_NOT_FOUND",
    "REASON_CHAT_FORBIDDEN",
    "REASON_CHAT_NOT_FOUND",
    "GuardDecision",
    "DeadTargetTracker",
    "BotLoopSettings",
    "BotLoopGuardSettings",
    "BotLoopGuard",
    "DeliveryGuards",
    "classify_delivery_error",
]
