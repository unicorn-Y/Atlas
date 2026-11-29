"""Channel gateway — the single owner of channel lifecycle, routing and queues.

Every adapter implements the frozen :mod:`atlas.channels.contract`. The gateway
(:class:`ChannelManager`):

- registers adapter factories (:meth:`register_channel`) and starts/stops every
  enabled channel;
- reconciles runtime :meth:`ChannelManager.configure` changes per channel: an
  enabled/disabled/url edit restarts only that channel's supervisor;
- reads channel secrets from configs first, then the credential store
  (:mod:`atlas.channels.credentials`) so ``POST /api/channels/credential``
  values work for both webhook verification and outbound signing;
- supervises each adapter with reconnect backoff (1s ×2, cap 30s, jittered) and
  pauses on unrecoverable :class:`AdapterAuthError`;
- funnels inbound events through the durable ingress queue
  (:mod:`atlas.channels.ingress`), then gating (:mod:`atlas.channels.gating`)
  and route resolution (:mod:`atlas.channels.routing`) before handing the event
  to the injected dispatcher (Wave 2 wires the real agent dispatch);
- sends outbound traffic through the durable delivery queue
  (:mod:`atlas.channels.delivery`).

Adapters never import agent code; the dispatcher seam is the only outbound edge.
"""

from __future__ import annotations

import asyncio
import contextvars
import contextlib
import json
import logging
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas.channels.burst_control import BurstableIngress, burst_key, is_command
from atlas.channels.contract import (
    Attachment,
    ChannelAdapter,
    ChannelAdapterError,
    MessageEvent,
)
from atlas.channels.credentials import ChannelCredentialStore, channel_credentials
from atlas.channels.delivery import DeliveryQueue, OutboundRecord
from atlas.channels.delivery_guards import DeliveryGuards
from atlas.channels.gating import (
    MentionFacts,
    MentionPolicy,
    gate_dm,
    gate_group,
    gate_mention,
)
from atlas.channels.ingress import IngressQueue
from atlas.channels.routing import resolve_route
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

_CURRENT_CAUSALITY: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "atlas_channel_causality", default=None
)

#: Gateway-side dispatch seam: routed event + resolved agent (Wave 2 wiring).
DispatchHandler = Callable[[MessageEvent, str | None], Awaitable[None]]
AdapterFactory = Callable[
    [dict[str, Any], Callable[[MessageEvent], Awaitable[None]]], ChannelAdapter
]

DEFAULT_POLICY: dict[str, Any] = {
    "dm_policy": "open",
    "dm_allowlist": ["*"],
    "allow_when_empty": True,
    "group_policy": "open",
    "group_allowlist": [],
    "require_mention": False,
}

#: Approval answers must bypass the burst window: a delayed "允许"/"拒绝" stalls
#: the run that is already parked on the approval future.
_CONTROL_REPLY_WORDS = frozenset({"允许", "拒绝"})


def _is_control_reply(text: str) -> bool:
    parts = str(text or "").strip().split()
    return bool(parts) and parts[0] in _CONTROL_REPLY_WORDS


class AdapterAuthError(ChannelAdapterError):
    """Unrecoverable credential/configuration failure — the channel is paused."""


class WebhookError(ChannelAdapterError):
    """Webhook request rejected (bad signature / bad payload)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def compute_backoff(
    attempt: int,
    *,
    initial: float = 1.0,
    factor: float = 2.0,
    cap: float = 30.0,
    jitter: float = 0.25,
    rng: random.Random | None = None,
) -> float:
    """OpenClaw reconnect backoff: ``min(cap, initial·factor^(n-1))`` plus jitter."""
    base = min(cap, initial * (factor ** max(0, attempt - 1)))
    if jitter <= 0:
        return base
    roll = rng.random() if rng is not None else random.random()
    return base * (1.0 + jitter * roll)


@dataclass(slots=True)
class ChannelState:
    name: str
    enabled: bool = False
    running: bool = False
    paused: bool = False
    last_error: str = ""
    received: int = 0
    delivered: int = 0
    dropped: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class ChannelManager:
    def __init__(
        self,
        *,
        db_path: str | Path,
        config_path: str | Path | None = None,
        dispatcher: DispatchHandler | None = None,
        credentials: ChannelCredentialStore | None = None,
        backoff_initial: float = 1.0,
        backoff_factor: float = 2.0,
        backoff_cap: float = 30.0,
        backoff_jitter: float = 0.25,
        stable_reset_seconds: float = 30.0,
        delivery_interval: float = 0.5,
        rng: random.Random | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.ingress = IngressQueue(db_path)
        # HPACK-16: a `sending` row whose lease expired is an unobserved outcome,
        # never a licence to resend; only an explicit operator resolve requeues it.
        self.delivery = DeliveryQueue(db_path, fence_stale_sending=True)
        self.guards = DeliveryGuards.from_paths(
            dead_targets_path=Path(db_path).with_name("channel_dead_targets.sqlite"),
        )
        # HPACK-23: one debounce/hard-cap coalescer per sender+kind, with a
        # command barrier so a slash command never overtakes held input.
        self._burst_gate = BurstableIngress(self._accept_event)
        self._burst_task: asyncio.Task[None] | None = None
        # Burst keys with input already admitted and not yet drained: the only
        # follow-ups that may be coalesced are the sender's own still-queued ones.
        self._inflight_burst_keys: set[tuple[str, ...]] = set()
        self.config_path = Path(config_path) if config_path else None
        self.credentials = credentials or channel_credentials
        self.registry: dict[str, AdapterFactory] = {}
        self.configs: dict[str, dict[str, Any]] = {}
        self.adapters: dict[str, ChannelAdapter] = {}
        self.states: dict[str, ChannelState] = {}
        self.bindings: list[dict[str, Any]] = []
        self.agent_ids: list[str] | None = None
        self.policies: dict[str, dict[str, Any]] = {}
        self.pairing_store: Any = None
        self._dispatcher = dispatcher
        self._control_handler: Callable[[MessageEvent], Awaitable[bool]] | None = None
        self._delivery_failure_handler: (
            Callable[[OutboundRecord, str], Awaitable[None]] | None
        ) = None
        self._backoff = (backoff_initial, backoff_factor, backoff_cap, backoff_jitter)
        self._stable_reset_seconds = stable_reset_seconds
        self._delivery_interval = delivery_interval
        self._rng = rng
        self._stopping = False
        self._started = False
        self._supervisor_tasks: dict[str, asyncio.Task[None]] = {}
        self._reconcile_task: asyncio.Task[None] | None = None
        self._pending_reconcile: set[str] = set()
        self._channel_reconcile_locks: dict[str, asyncio.Lock] = {}
        # Config snapshot each running adapter was constructed with — lets the
        # runtime reconcile tell "already running this exact config" apart from
        # "config changed, reconnect this one channel".
        self._adapter_configs: dict[str, dict[str, Any]] = {}
        self._delivery_task: asyncio.Task[None] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._drain_requested = False
        self._drain_lock = asyncio.Lock()
        self.audio_transcriber = None
        if self.config_path is not None and self.config_path.exists():
            self._load_configs()

    # -- registration / configuration -------------------------------------------

    def register_channel(self, name: str, factory: AdapterFactory) -> None:
        """Add an adapter factory; ``factory(config, dispatcher) -> ChannelAdapter``."""
        self.registry[str(name)] = factory
        self.states.setdefault(str(name), ChannelState(str(name)))

    def validate_target(self, channel: str, target: str) -> tuple[str, str]:
        """Validate one manual destination against the registered channel config."""
        name = str(channel or "").strip().lower()
        destination = str(target or "").strip()
        if name not in self.registry:
            raise ValueError(f"渠道未注册：{name or '(empty)'}")
        if not (self.configs.get(name) or {}).get("enabled"):
            raise ValueError(f"渠道未启用：{name}")
        if not destination:
            raise ValueError("发送目标不能为空")
        if len(destination) > 512:
            raise ValueError("发送目标不能超过 512 个字符")
        if any(ord(char) < 32 or ord(char) == 127 for char in destination):
            raise ValueError("发送目标不能包含控制字符")
        return name, destination

    def configure(
        self, name: str, config: dict[str, Any], *, persist: bool = True
    ) -> dict[str, Any]:
        """Merge non-secret channel config (secrets go through credentials).

        While the gateway is running, a change to the channel's connection
        shape (enabled flag or any other adapter-visible value) incrementally
        restarts only that channel's supervisor/adapter; other channels keep
        running untouched and a write that changes nothing reconnects nothing.
        Before ``start()`` (or after ``stop()``) there is nothing to reconcile:
        ``start()`` reads the already-updated config.
        """
        previous = dict(self.configs.get(name) or {})
        current = dict(previous)
        current.update(config or {})
        self.configs[name] = current
        state = self._state(name)
        state.enabled = bool(current.get("enabled", False))
        if self._started and self._connection_changed(previous, current):
            self._schedule_reconcile(name)
        if persist:
            self._save_configs()
        return dict(current)

    @staticmethod
    def _connection_changed(previous: dict[str, Any], current: dict[str, Any]) -> bool:
        """Whether the adapter must be (re)started to apply the new config."""
        if bool(previous.get("enabled", False)) != bool(current.get("enabled", False)):
            return True
        if not current.get("enabled", False):
            return False
        return any(
            key != "enabled" and previous.get(key) != value
            for key, value in current.items()
        )

    def _schedule_reconcile(self, name: str) -> None:
        """Queue one incremental supervisor restart for a configured channel.

        Safe under deferred startup: the task only exists while the gateway is
        started, and a sync caller without a running loop keeps the config
        change (it still applies on the channel's next natural reconnect).
        """
        self._pending_reconcile.add(name)
        if self._reconcile_task is not None and not self._reconcile_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._pending_reconcile.discard(name)
            logger.warning(
                "渠道 %s 配置变更落在无事件循环的调用里，将在下次重连时生效", name
            )
            return
        self._reconcile_task = loop.create_task(
            self._reconcile_loop(), name="atlas-channel-reconcile"
        )

    async def _reconcile_loop(self) -> None:
        while self._pending_reconcile and not self._stopping:
            name = next(iter(self._pending_reconcile))
            self._pending_reconcile.discard(name)
            await self._reconcile_channel(name)

    async def restart_channel(self, name: str) -> bool:
        """Restart one enabled adapter to apply newly stored credentials.

        Returns whether a new channel supervisor was scheduled. Disabled
        channels and gateways that have not started keep the credential for
        the channel's next enable/start without starting anything here.
        """
        if (
            name not in self.registry
            or not self._started
            or self._stopping
            or not (self.configs.get(name) or {}).get("enabled", False)
        ):
            return False
        return await self._reconcile_channel(name, force=True)

    async def _reconcile_channel(self, name: str, *, force: bool = False) -> bool:
        """Start/stop/restart at most one channel's supervisor — never the gateway."""
        if name not in self.registry:
            return False
        lock = self._channel_reconcile_locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_reconcile_locks[name] = lock
        async with lock:
            config = dict(self.configs.get(name) or {})
            enabled = bool(config.get("enabled", False))
            if (
                not force
                and not self._stopping
                and enabled
                and name in self._supervisor_tasks
                and self._adapter_configs.get(name) == config
            ):
                return False  # already running exactly this config
            old = self._supervisor_tasks.get(name)
            if old is not None:
                old.cancel()
                await asyncio.gather(old, return_exceptions=True)
                self._supervisor_tasks.pop(name, None)
            stale = self.adapters.pop(name, None)
            if stale is not None:
                with contextlib.suppress(Exception):
                    await stale.stop()
            self._adapter_configs.pop(name, None)
            if self._stopping or not self._started or not enabled:
                return False
            self._state(name).last_error = ""
            self._supervisor_tasks[name] = asyncio.create_task(
                self._supervise(name), name=f"atlas-channel-supervisor-{name}"
            )
            return True

    def set_policy(self, channel: str, policy: dict[str, Any]) -> None:
        merged = dict(DEFAULT_POLICY)
        merged["dm_allowlist"] = list(DEFAULT_POLICY["dm_allowlist"])
        merged["group_allowlist"] = list(DEFAULT_POLICY["group_allowlist"])
        merged.update(self.policies.get(channel) or {})
        merged.update(policy or {})
        self.policies[channel] = merged
        self._save_configs()

    def set_bindings(self, bindings: list[dict[str, Any]]) -> None:
        self.bindings = list(bindings or [])

    def set_agent_ids(self, agent_ids: list[str] | None) -> None:
        self.agent_ids = list(agent_ids) if agent_ids is not None else None

    def set_dispatcher(self, dispatcher: DispatchHandler | None) -> None:
        self._dispatcher = dispatcher

    def set_control_handler(self, handler: Callable[[MessageEvent], Awaitable[bool]]) -> None:
        """Handle admitted approval replies even when a run occupies the drain."""
        self._control_handler = handler

    def set_delivery_failure_handler(
        self, handler: Callable[[OutboundRecord, str], Awaitable[None]],
    ) -> None:
        self._delivery_failure_handler = handler

    async def _report_delivery_failure(self, record: OutboundRecord, detail: str) -> None:
        if self._delivery_failure_handler is None:
            return
        try:
            await self._delivery_failure_handler(record, detail)
        except Exception:
            logger.exception("渠道发送失败通知未送达")

    def _state(self, name: str) -> ChannelState:
        return self.states.setdefault(name, ChannelState(name))

    def _load_configs(self) -> None:
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            stored_policies = data.get("__atlas_policies__")
            if isinstance(stored_policies, dict):
                for channel, saved_policy in stored_policies.items():
                    if not isinstance(saved_policy, dict):
                        continue
                    policy = dict(DEFAULT_POLICY)
                    policy["dm_allowlist"] = list(DEFAULT_POLICY["dm_allowlist"])
                    policy["group_allowlist"] = list(DEFAULT_POLICY["group_allowlist"])
                    allowed_policies = {
                        "dm_policy": {"disabled", "pairing", "open", "allowlist"},
                        "group_policy": {"disabled", "open", "allowlist"},
                    }
                    for key, allowed in allowed_policies.items():
                        if saved_policy.get(key) in allowed:
                            policy[key] = saved_policy[key]
                    for key in ("dm_allowlist", "group_allowlist"):
                        entries = saved_policy.get(key)
                        if isinstance(entries, list):
                            policy[key] = list(dict.fromkeys(
                                entry.strip() for entry in entries
                                if isinstance(entry, str) and entry.strip()
                            ))
                    for key in ("allow_when_empty", "require_mention"):
                        if isinstance(saved_policy.get(key), bool):
                            policy[key] = saved_policy[key]
                    self.policies[str(channel)] = policy
            for name, config in data.items():
                if name == "__atlas_policies__":
                    continue
                if isinstance(config, dict):
                    self.configs[name] = dict(config)
                    self._state(name).enabled = bool(config.get("enabled", False))

    def _save_configs(self) -> None:
        if self.config_path is None:
            return
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        data = {name: dict(config) for name, config in self.configs.items()}
        if self.policies:
            data["__atlas_policies__"] = {
                name: dict(policy) for name, policy in self.policies.items()
            }
        self.config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # -- lifecycle ----------------------------------------------------------------

    async def start(self) -> None:
        self._stopping = False
        self._started = True
        # Startup fence: this process owns no in-flight send yet, so every
        # `sending` row belongs to a dead owner — including a fast restart
        # inside the lease window. Fence them as unknown, never resend.
        self.delivery.recover_after_crash(fence_all=True)
        self._pending_reconcile.clear()
        self._reconcile_task = None
        for name in self.registry:
            config = self.configs.get(name) or {}
            state = self._state(name)
            state.enabled = bool(config.get("enabled", False))
            state.paused = False
            if not state.enabled:
                continue
            self._supervisor_tasks[name] = asyncio.create_task(
                self._supervise(name), name=f"atlas-channel-supervisor-{name}"
            )
        self._delivery_task = asyncio.create_task(
            self._delivery_loop(), name="atlas-channel-delivery"
        )
        self._burst_task = asyncio.create_task(
            self._burst_gate.run_forever(), name="atlas-channel-burst"
        )

    async def stop(self) -> None:
        self._stopping = True
        self._started = False
        self._pending_reconcile.clear()
        # Stop the reconciler first so it cannot spawn a supervisor after the
        # snapshot below (deferred startup/shutdown safety).
        if self._reconcile_task is not None and not self._reconcile_task.done():
            self._reconcile_task.cancel()
            await asyncio.gather(self._reconcile_task, return_exceptions=True)
        self._reconcile_task = None
        # Held burst input is promoted into the durable ingress queue before the
        # workers stop, so a shutdown inside the debounce window loses nothing.
        with contextlib.suppress(Exception):
            await self._burst_gate.flush_all()
        tasks = list(self._supervisor_tasks.values())
        if self._delivery_task is not None:
            tasks.append(self._delivery_task)
        if self._drain_task is not None:
            tasks.append(self._drain_task)
        if self._burst_task is not None:
            tasks.append(self._burst_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._supervisor_tasks.clear()
        self._delivery_task = None
        self._drain_task = None
        self._burst_task = None
        self._inflight_burst_keys.clear()
        for adapter in list(self.adapters.values()):
            with contextlib.suppress(Exception):
                await adapter.stop()
        self.adapters.clear()
        self._adapter_configs.clear()

    async def _supervise(self, name: str) -> None:
        initial, factor, cap, jitter = self._backoff
        state = self._state(name)
        attempt = 0
        while not self._stopping:
            config = dict(self.configs.get(name) or {})
            if not config.get("secret"):
                stored = self._credential_secret(name)
                if stored:
                    # Secrets live in the credential store, not configs: hand
                    # the adapter the same effective secret handle_webhook uses.
                    config["secret"] = stored
            self._adapter_configs[name] = dict(config)
            factory = self.registry.get(name)
            if factory is None:
                return
            adapter = factory(config, self._event_sink())
            self.adapters[name] = adapter
            stable_since = time.monotonic()
            try:
                state.running = True
                state.paused = False
                await adapter.start()
                worker = getattr(adapter, "worker_task", None)
                if worker is not None:
                    await worker
                else:  # passive adapters (webhook): idle until superseded/stopped
                    while not self._stopping and self.adapters.get(name) is adapter:
                        await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except AdapterAuthError as exc:
                state.running = False
                state.paused = True
                state.last_error = str(exc)
                logger.warning("渠道 %s 已暂停： %s", name, exc)
                return
            except Exception as exc:
                state.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("渠道 %s 连接中断", name)
            finally:
                state.running = False
                with contextlib.suppress(Exception):
                    await adapter.stop()
            if self._stopping or not (self.configs.get(name) or {}).get("enabled"):
                return
            if time.monotonic() - stable_since >= self._stable_reset_seconds:
                attempt = 0  # a stable run resets the reconnect ladder
            attempt += 1
            delay = compute_backoff(
                attempt, initial=initial, factor=factor, cap=cap, jitter=jitter, rng=self._rng
            )
            await asyncio.sleep(delay)

    # -- inbound pipeline ------------------------------------------------------------

    def _event_sink(self) -> Callable[[MessageEvent], Awaitable[None]]:
        async def sink(event: MessageEvent) -> None:
            text = str(event.text or "")
            if is_command(text):
                # Command barrier: everything this chat already held is emitted
                # first, so a /stop can never overtake the input before it.
                for merged in self._burst_gate.controller.flush(event):
                    await self._accept_event(merged.event)
                await self._accept_event(event)
                return
            # Approval answers must never wait behind the burst window; other
            # input coalesces only while the channel is actually busy — an idle
            # single message keeps its immediate path.
            if (
                _is_control_reply(text)
                or self.ingress.is_duplicate(event)
                or not self._burst_should_hold(event)
            ):
                await self._accept_event(event)
                return
            await self._burst_gate.handle(event)

        return sink

    def _burst_should_hold(self, event: MessageEvent) -> bool:
        """Whether this event must wait for the burst window.

        Only a *busy* sender's follow-up buffers: the same key already has held
        events, or the previous message of this exact sender/kind is still
        queued (drain in flight). Other senders, duplicates and an idle first
        message keep the immediate path.
        """
        if self._burst_task is None or self._burst_task.done():
            return False
        key = burst_key(event)
        if key in self._burst_gate.controller.pending_keys():
            return True
        if self._drain_task is None or self._drain_task.done():
            return False
        return key in self._inflight_burst_keys

    async def _accept_event(self, event: MessageEvent) -> None:
        state = self._state(event.channel)
        state.received += 1
        loop_ok, loop_state = self.guards.bot_loop.admit(event)
        if not loop_ok:
            state.dropped += 1
            logger.warning(
                "bot loop guard 抑制入站 channel=%s chat=%s sender=%s state=%s",
                event.channel, event.chat_id, event.sender_id, loop_state,
            )
            return
        admitted, reason = self.ingress.admit_bot_event(event)
        if not admitted:
            state.dropped += 1
            logger.warning(
                "丢弃 bot 回环消息 channel=%s account=%s chat=%s sender=%s event=%s reason=%s causal_id=%s",
                event.channel, event.account, event.chat_id, event.sender_id,
                event.event_id, reason, event.causal_id,
            )
            return
        accepted = self.ingress.enqueue_inbound(event)
        if not accepted:
            logger.debug("丢弃重复入站事件 %s/%s", event.channel, event.event_id)
            return
        self._inflight_burst_keys.add(burst_key(event))
        if self.audio_transcriber is not None:
            from atlas.channels.audio import enrich_audio_event

            adapter = self.adapters.get(event.channel)
            downloader = getattr(adapter, "download_inbound_audio", None)
            if await enrich_audio_event(event, self.audio_transcriber, downloader):
                self.ingress.update_inbound_event(event)
        if self._control_handler is not None and self._admit(event):
            if await self._control_handler(event):
                self.ingress.ack_event(event)
                return
        self._schedule_drain()

    def _schedule_drain(self) -> None:
        # Flag + single worker: a drain that is already exiting re-checks the
        # flag, so an event enqueued right after the last claim is not missed.
        self._drain_requested = True
        if self._drain_task is not None and not self._drain_task.done():
            return
        self._drain_task = asyncio.create_task(self._drain(), name="atlas-channel-drain")

    def _admit(self, event: MessageEvent) -> bool:
        policy = self.policies.get(event.channel) or dict(DEFAULT_POLICY)
        if event.is_group:
            decision = gate_group(
                str(policy.get("group_policy", "open")),
                event.sender_id,
                list(policy.get("group_allowlist") or []),
                dm_allowlist=list(policy.get("dm_allowlist") or []),
            )
            if decision.allowed and policy.get("require_mention"):
                implicit = ("reply_to_bot",) if event.reply_to_event_id else ()
                facts = MentionFacts(was_mentioned=event.is_mention, implicit=implicit)
                mention = gate_mention(facts, MentionPolicy(is_group=True, require_mention=True))
                return not mention.should_skip
            return decision.allowed
        decision = gate_dm(
            str(policy.get("dm_policy", "open")),
            event.sender_id,
            list(policy.get("dm_allowlist") or []),
            paired_ids=(self.pairing_store.approved_dm_ids(event.channel) if self.pairing_store else None),
            allow_when_empty=bool(policy.get("allow_when_empty", False)),
        )
        return decision.allowed

    async def _drain(self) -> None:
        async with self._drain_lock:
            while self._drain_requested and not self._stopping:
                self._drain_requested = False
                while True:
                    batch = self.ingress.claim_batch(limit=8, worker_id="gateway")
                    if not batch:
                        # Everything admitted so far is dispatched; the next
                        # message from a sender starts a fresh burst episode.
                        self._inflight_burst_keys.clear()
                        break
                    for record in batch:
                        event = record.event
                        state = self._state(event.channel)
                        if not self._admit(event):
                            state.dropped += 1
                            policy = self.policies.get(event.channel) or dict(DEFAULT_POLICY)
                            if not event.is_group and policy.get("dm_policy") == "pairing" and self.pairing_store:
                                try:
                                    created = await asyncio.to_thread(
                                        self.pairing_store.create_dm_request,
                                        event.channel, event.sender_id, event.sender_id,
                                    )
                                    if created:
                                        await self.send(event.channel, event.sender_id,
                                                        "配对请求已发送给 Atlas 管理员，批准后可继续私信。")
                                except (ChannelAdapterError, sqlite3.Error, OSError, ValueError, TypeError,
                                        KeyError, AttributeError, RuntimeError, TimeoutError) as exc:
                                    logger.warning("无法创建 DM 配对请求 %s/%s: %s", event.channel, event.sender_id, exc)
                            self.ingress.ack(record.id)
                            logger.info("入站事件被门控拒绝 %s/%s", event.channel, event.event_id)
                            continue
                        agent_id = resolve_route(self.bindings, event, agent_ids=self.agent_ids)
                        if agent_id is None and self.bindings:
                            state.dropped += 1
                            self.ingress.ack(record.id)
                            logger.warning(
                                "入站事件无路由 %s/%s（fail closed）", event.channel, event.event_id
                            )
                            continue
                        if self._dispatcher is None:
                            # Wave 2 wires the real dispatcher; keep the event queued.
                            self.ingress.fail(record.id, "dispatcher 未接入", retryable=True)
                            self._drain_requested = False
                            return
                        try:
                            token = _CURRENT_CAUSALITY.set({
                                "source_channel": event.source_channel or event.channel,
                                "source_event_id": event.source_event_id or event.event_id,
                                "causal_id": event.causal_id or f"{event.channel}:{event.event_id}",
                                "bot_depth": event.bot_depth,
                            })
                            try:
                                await self._dispatcher(event, agent_id)
                            finally:
                                _CURRENT_CAUSALITY.reset(token)
                        except Exception as exc:
                            logger.exception("渠道入站任务处理失败 %s", event.channel)
                            self.ingress.fail(
                                record.id, f"{type(exc).__name__}: {exc}", retryable=True
                            )
                        else:
                            self.ingress.ack(record.id)

    # -- outbound pipeline -------------------------------------------------------------

    async def send(
        self,
        channel: str,
        chat_id: str,
        content: str,
        *,
        account: str = "",
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
        key: str | None = None,
    ) -> str:
        """Queue one outbound message; returns its idempotency key."""
        # HPACK-38: every channel-bound reply leaves through the one egress
        # scrub. Adapters repeat it defensively; here it covers every caller
        # (gateway bridge, manual send, test message) before the durable queue.
        content = redact_for_egress(str(content or ""))
        cause = _CURRENT_CAUSALITY.get()
        if cause is not None or reply_to:
            metadata = dict(metadata or {})
            if reply_to:
                # The channel contract carries the thread in `reply_to`; the
                # delivery guards use it to kill one topic, never the whole chat.
                metadata.setdefault("thread_id", str(reply_to))
        if cause is not None:
            metadata["_atlas"] = {**cause, "bot_depth": min(100, int(cause.get("bot_depth", 0)) + 1)}
        payload = None
        if attachments:
            from dataclasses import asdict

            payload = [asdict(item) for item in attachments]
        return self.delivery.enqueue(
            channel, chat_id, content,
            account=account, reply_to=reply_to,
            attachments=payload, metadata=metadata, key=key,
        )

    async def send_test(self, channel: str, chat_id: str, text: str = "") -> str:
        return await self.send(
            channel, chat_id, text or "Atlas 渠道测试消息", metadata={"test": True}
        )

    async def _delivery_loop(self) -> None:
        # One failed cycle must not silently strand every queued reply: the
        # pump logs the exception and retries on the next interval. Only
        # cancellation ends the loop.
        while not self._stopping:
            try:
                await self.drain_delivery()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("渠道发送泵异常，将在下个周期重试")
            await asyncio.sleep(self._delivery_interval)

    async def drain_delivery(self) -> int:
        """Pump every due outbound message once; returns the processed count."""
        sent = 0
        while True:
            due = self.delivery.claim_due(limit=8, worker_id="gateway")
            if not due:
                return sent
            for record in due:
                sent += 1
                state = self._state(record.channel)
                thread_id = str(
                    (record.metadata or {}).get("thread_id") or record.reply_to or ""
                )
                verdict = self.guards.is_dead_target(
                    record.channel, record.chat_id, thread_id
                )
                if verdict.dead:
                    self.delivery.mark_dead(
                        record.id,
                        f"dead_{verdict.scope}: {verdict.reason}",
                        dead_target=True,
                    )
                    state.dropped += 1
                    logger.info(
                        "跳过不可达目标 channel=%s chat=%s thread=%s scope=%s reason=%s",
                        record.channel, record.chat_id, thread_id,
                        verdict.scope, verdict.reason,
                    )
                    continue
                adapter = self.adapters.get(record.channel)
                if adapter is None:
                    self.delivery.fail(record.id, f"渠道 {record.channel} 未运行", retryable=True)
                    await self._report_delivery_failure(record, "渠道未运行，消息已排队重试。")
                    continue
                try:
                    attachments = [Attachment(**item) for item in (record.attachments or [])]
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "渠道待发送消息附件格式无效 %s: %s", record.channel, exc,
                    )
                    self.delivery.fail(record.id, f"Invalid attachment metadata: {exc}", retryable=False)
                    await self._report_delivery_failure(record, "消息附件信息无效，未发送。")
                    continue
                try:
                    result = await adapter.send(
                        record.chat_id, record.content,
                        reply_to=record.reply_to,
                        attachments=attachments or None,
                        metadata=record.metadata,
                    )
                except AdapterAuthError as exc:
                    logger.exception("渠道鉴权失败 %s", record.channel)
                    self.delivery.fail(record.id, str(exc), retryable=False)
                    await self._report_delivery_failure(record, "渠道鉴权失败，消息未送达。")
                except Exception as exc:
                    logger.exception("渠道消息发送失败 %s", record.channel)
                    error = f"{type(exc).__name__}: {exc}"
                    failure = self.guards.record_send_failure(
                        record.channel, record.chat_id, thread_id, error
                    )
                    self.delivery.fail(
                        record.id, error,
                        retryable=not failure.dead,
                        dead_target=failure.dead,
                    )
                    await self._report_delivery_failure(
                        record,
                        "渠道目标不可达，消息不再重试。"
                        if failure.dead else "渠道发送失败，消息已排队重试。",
                    )
                else:
                    if result.ok:
                        self.delivery.mark_delivered(record.id, result.message_id)
                        self.guards.record_send_success(
                            record.channel, record.chat_id, thread_id
                        )
                        self.guards.record_outbound(
                            record.chat_id, record.content, record.metadata,
                            channel=record.channel,
                        )
                        state.delivered += 1
                        if not (record.metadata or {}).get("test"):
                            self.ingress.record_outbound_bot_content(
                                record.content, channel=record.channel, account=record.account,
                                chat_id=record.chat_id,
                                causal_id=str((record.metadata or {}).get("_atlas", {}).get("causal_id", "")),
                            )
                    else:
                        logger.warning("渠道发送未成功 %s", record.channel)
                        error = result.error or "发送失败"
                        failure = self.guards.record_send_failure(
                            record.channel, record.chat_id, thread_id, error
                        )
                        self.delivery.fail(
                            record.id, error,
                            retryable=bool(result.retryable) and not failure.dead,
                            dead_target=failure.dead,
                        )
                        await self._report_delivery_failure(
                            record,
                            "渠道目标不可达，消息不再重试。"
                            if failure.dead else "渠道发送失败，消息未送达。",
                        )

    # -- webhook ingress ------------------------------------------------------------------

    def _credential_secret(self, name: str) -> str:
        """Secret kept in the credential store for one channel (never logged)."""
        try:
            stored = self.credentials.get(name, "secret")
        except Exception:
            logger.exception("渠道 %s 凭据读取失败", name)
            return ""
        return str(stored or "")

    def _effective_secret(self, name: str) -> str:
        """Explicit ``configs["secret"]`` wins; the credential store fills the gap."""
        configured = str((self.configs.get(name) or {}).get("secret") or "")
        if configured:
            return configured
        return self._credential_secret(name)

    async def handle_webhook(
        self,
        channel: str,
        headers: dict[str, str],
        body: bytes | str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Verify + normalize one webhook request and push it through the pipeline."""
        config = self.configs.get(channel) or {}
        secret = self._effective_secret(channel)
        if secret:
            from atlas.channels.adapters.webhook import verify_hmac

            if not verify_hmac(secret, headers, body, now=now):
                raise WebhookError(401, "webhook 签名无效或已过期。")
        elif not config.get("allow_unsigned"):
            raise WebhookError(403, "该渠道未配置 webhook secret，拒绝未签名请求。")
        try:
            payload = json.loads(bytes(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise WebhookError(400, "webhook 载荷不是合法 JSON。") from exc
        if not isinstance(payload, dict):
            raise WebhookError(400, "webhook 载荷必须是 JSON 对象。")
        from atlas.channels.adapters.webhook import parse_inbound

        try:
            event = parse_inbound(
                payload, channel=channel, account=str(config.get("account") or "")
            )
        except ValueError as exc:
            raise WebhookError(422, str(exc)) from exc
        await self._event_sink()(event)
        return {"ok": True, "event_id": event.event_id, "channel": channel}

    # -- introspection ---------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        channels = []
        for name in self.registry:
            state = self._state(name)
            config = self.configs.get(name) or {}
            adapter = self.registry.get(name)
            available = True
            capabilities: dict[str, Any] = {}
            if adapter is not None:
                try:
                    available = bool(adapter.is_available())
                except (TypeError, ValueError):
                    available = False
                try:
                    capabilities = dict(adapter.capabilities())
                except (AttributeError, TypeError, ValueError):
                    capabilities = {}
            channels.append({
                "name": name,
                "policy": {**DEFAULT_POLICY, **(self.policies.get(name) or {})},
                "enabled": state.enabled or bool(config.get("enabled", False)),
                "running": state.running,
                "paused": state.paused,
                "available": available,
                "capabilities": capabilities,
                "last_error": state.last_error,
                "health": {
                    "running": state.running,
                    "paused": state.paused,
                    "last_error": state.last_error,
                    "dead_targets": self.guards.dead_targets.stats(),
                },
                "counts": {
                    "received": state.received,
                    "delivered": state.delivered,
                    "dropped": state.dropped,
                    "inbound_pending": self.ingress.pending_count(channel=name),
                    "outbound": self.delivery.counts(channel=name),
                },
            })
        return {
            "channels": channels,
            "dispatcher_connected": self._dispatcher is not None,
        }

    def close(self) -> None:
        self.ingress.close()
        self.delivery.close()
        self.guards.close()


__all__ = [
    "AdapterAuthError",
    "AdapterFactory",
    "ChannelManager",
    "ChannelState",
    "DispatchHandler",
    "DEFAULT_POLICY",
    "WebhookError",
    "compute_backoff",
]
