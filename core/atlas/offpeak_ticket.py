"""Local off-peak ticket ledger + resident-execution handoff.

ZCode's off-peak scheduler asks a cloud quota service for a *ticket* before a
queued idle task may run: availability → take ticket → queue position →
status/next_poll → settle.  Atlas is local-first, so this module provides the
same ticket contract as a **local ledger**: operators can disable tickets
(``ATLAS_OFFPEAK_TICKETS=disabled``), cap concurrency, and every state
transition is inspectable instead of hidden in a remote service.

The ledger is intentionally independent from :class:`IdleTaskQueue`: a task may
exist without a ticket (legacy rows), and an expired ticket never deletes the
task.  The UI joins both so the user sees "位置 #N", expiry and next poll.

Ticket states mirror ZCode: ``ready``, ``active``, ``paused``, ``expired``,
``settled``.  Error codes 3102/3106 are returned as ``error_code`` so callers
can distinguish "expired" from "not found" without parsing prose.

Resident execution
------------------
A long-running idle CLI can outlive one ticket.  :class:`ResidentExecutionRegistry`
records ``resident`` executions and supports the handoff events
``ticket_needed`` (issue a replacement ticket), ``user_takeover``,
``ticket_released`` and ``completed``.  :class:`ResidentSupervisor` is the
testable seam that turns those events into executor lifecycle calls; the real
CLI/agent process is injected, so a headless test can run the whole contract
without a resident process.
"""

from __future__ import annotations

import inspect
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TICKET_READY = "ready"
TICKET_ACTIVE = "active"
TICKET_PAUSED = "paused"
TICKET_EXPIRED = "expired"
TICKET_SETTLED = "settled"
TICKET_STATES = frozenset({TICKET_READY, TICKET_ACTIVE, TICKET_PAUSED, TICKET_EXPIRED, TICKET_SETTLED})

ERROR_EXPIRED = 3102
ERROR_SETTLED = 3106
ERROR_NOT_FOUND = 404

RESIDENT_STATES = frozenset({"resident", "user_takeover", "ticket_released", "completed"})


def _now() -> float:
    return time.time()


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


class TicketError(ValueError):
    """Ticket transition or availability error."""


class TicketUnavailableError(TicketError):
    """No ticket can be issued right now (quota/concurrency)."""


class TicketNotFoundError(LookupError):
    """No ticket with this id."""


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class OffpeakTicketStore:
    """SQLite ticket ledger with availability, pause/resume and settlement."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from atlas.config import get_config

            path = get_config().db_path.parent / "offpeak-tickets.sqlite"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS offpeak_tickets ("
                "id TEXT PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ready', "
                "queue_position INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, "
                "issued_at REAL NOT NULL, expires_at REAL NOT NULL, next_poll_after REAL NOT NULL DEFAULT 0, "
                "paused_at REAL NOT NULL DEFAULT 0, settled_at REAL NOT NULL DEFAULT 0, "
                "pause_reason TEXT NOT NULL DEFAULT '', resume_count INTEGER NOT NULL DEFAULT 0, "
                "renewal_id TEXT NOT NULL DEFAULT '', previous_state TEXT NOT NULL DEFAULT '', "
                "updated_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_offpeak_tickets_task "
                "ON offpeak_tickets(task_id, created_at)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS offpeak_residents ("
                "ticket_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, renewal_id TEXT NOT NULL DEFAULT '', "
                "state TEXT NOT NULL DEFAULT 'resident', detail TEXT NOT NULL DEFAULT '', "
                "updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS offpeak_settlement_outbox ("
                "ticket_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT '', "
                "state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, "
                "last_error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL)"
            )

    # -- availability -------------------------------------------------------

    @staticmethod
    def _max_concurrent() -> int:
        try:
            return max(1, int(os.environ.get("ATLAS_OFFPEAK_TICKET_CONCURRENCY", "2")))
        except ValueError:
            return 2

    def availability(self, *, plan: str = "coding") -> dict[str, Any]:
        """Return whether taking a number is currently allowed.

        ``ATLAS_OFFPEAK_TICKETS=disabled`` turns the whole subsystem off (the
        local idle queue keeps working); ``ATLAS_OFFPEAK_PLAN`` lets an operator
        model a coding-plan gate.  Defaults are permissive.
        """
        if str(os.environ.get("ATLAS_OFFPEAK_TICKETS", "enabled")).lower() in {"0", "false", "disabled", "off"}:
            return {"available": False, "take_number": False, "plan": plan,
                    "reason": "tickets-disabled", "max_concurrent": self._max_concurrent(),
                    "active": self._active_count(), "next_poll_after": 0.0}
        configured_plan = str(os.environ.get("ATLAS_OFFPEAK_PLAN", "coding")).lower()
        if plan and configured_plan not in {"any", plan.lower()}:
            return {"available": False, "take_number": False, "plan": plan,
                    "reason": "plan-not-eligible", "max_concurrent": self._max_concurrent(),
                    "active": self._active_count(), "next_poll_after": 0.0}
        active = self._active_count()
        maximum = self._max_concurrent()
        return {
            "available": active < maximum,
            "take_number": active < maximum,
            "plan": plan,
            "reason": "" if active < maximum else "queue-full",
            "max_concurrent": maximum,
            "active": active,
            "next_poll_after": _now() + 5.0,
        }

    def _active_count(self) -> int:
        self.sweep()
        with sqlite3.connect(self.path) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM offpeak_tickets WHERE status IN ('ready','active','paused')",
            ).fetchone()[0])

    # -- ticket lifecycle ---------------------------------------------------

    def issue(self, task_id: str, *, ttl_seconds: float = 600.0, plan: str = "coding") -> dict[str, Any]:
        task = str(task_id or "").strip()
        if not task:
            raise TicketError("task_id 不能为空")
        self.sweep()
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            existing = db.execute(
                "SELECT * FROM offpeak_tickets WHERE task_id=? AND status IN ('ready','active','paused') "
                "ORDER BY created_at DESC LIMIT 1", (task,),
            ).fetchone()
            if existing is not None:
                return self._view(existing)
        availability = self.availability(plan=plan)
        if not availability["take_number"]:
            raise TicketUnavailableError(str(availability.get("reason") or "ticket-unavailable"))
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            tickets = db.execute(
                "SELECT status FROM offpeak_tickets WHERE status IN ('ready','active','paused') "
                "ORDER BY created_at",
            ).fetchall()
            position = len(tickets) + 1
            now = _now()
            ticket_id = f"tkt-{uuid.uuid4().hex[:16]}"
            db.execute(
                "INSERT INTO offpeak_tickets(id,task_id,status,queue_position,created_at,issued_at,"
                "expires_at,next_poll_after,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (ticket_id, task, TICKET_READY, position, now, now,
                 now + max(30.0, float(ttl_seconds or 600.0)), now + 5.0, now),
            )
            row = db.execute("SELECT * FROM offpeak_tickets WHERE id=?", (ticket_id,)).fetchone()
            return self._view(row)

    def get(self, ticket_id: str) -> dict[str, Any] | None:
        self.sweep()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM offpeak_tickets WHERE id=?", (ticket_id,)).fetchone()
        return self._view(row) if row is not None else None

    def list(self, *, task_id: str = "", include_terminal: bool = False) -> list[dict[str, Any]]:
        self.sweep()
        query = "SELECT * FROM offpeak_tickets"
        clauses, params = [], []
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        if not include_terminal:
            clauses.append("status IN ('ready','active','paused')")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY queue_position, created_at"
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, params).fetchall()
        return [self._view(row) for row in rows]

    def status(self, ticket_id: str) -> dict[str, Any]:
        ticket = self.get(ticket_id)
        if ticket is None:
            return {"ticket_id": ticket_id, "state": "not_found", "error_code": ERROR_NOT_FOUND}
        result = dict(ticket)
        if ticket["state"] == TICKET_EXPIRED:
            result["error_code"] = ERROR_EXPIRED
        elif ticket["state"] == TICKET_SETTLED:
            result["error_code"] = ERROR_SETTLED
        return result

    def batch_status(self, ticket_ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
        """Poll many tickets at once, including one shared ``next_poll_after``.

        ZCode batches ``POST /ticket/status`` and uses ``next_poll_after`` to
        schedule the next poll; returning one cursor here keeps the UI from
        issuing one timer per card.
        """
        ids = [str(item).strip() for item in (ticket_ids or []) if str(item).strip()][:500]
        tickets = [self.status(ticket_id) for ticket_id in ids]
        now = _now()
        return {
            "tickets": tickets,
            "count": len(tickets),
            "not_found": sum(1 for item in tickets if item.get("state") == "not_found"),
            "expired": sum(1 for item in tickets if item.get("state") == TICKET_EXPIRED),
            "next_poll_after": now + 5.0,
            "next_poll_in": 5.0,
        }

    def activate(self, ticket_id: str) -> dict[str, Any]:
        return self._transition(ticket_id, allowed={TICKET_READY}, target=TICKET_ACTIVE,
                                extra={"previous_state": TICKET_READY, "next_poll_after": _now() + 30.0})

    def pause(self, ticket_id: str, reason: str = "user") -> dict[str, Any]:
        return self._transition(
            ticket_id, allowed={TICKET_READY, TICKET_ACTIVE}, target=TICKET_PAUSED,
            extra={"pause_reason": str(reason or "user")[:200], "paused_at": _now()},
        )

    def resume(self, ticket_id: str, *, ttl_seconds: float = 600.0) -> dict[str, Any]:
        ticket = self.get(ticket_id)
        if ticket is None:
            raise TicketNotFoundError(ticket_id)
        if ticket["state"] == TICKET_ACTIVE:
            return ticket
        if ticket["state"] != TICKET_PAUSED:
            raise TicketError(f"ticket 当前状态 {ticket['state']}，不能续跑")
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE offpeak_tickets SET status=?,expires_at=?,next_poll_after=?,paused_at=0,"
                "resume_count=resume_count+1,updated_at=? WHERE id=?",
                (TICKET_READY, now + max(30.0, float(ttl_seconds or 600.0)), now + 5.0, now, ticket_id),
            )
            db.row_factory = sqlite3.Row
            return self._view(db.execute("SELECT * FROM offpeak_tickets WHERE id=?", (ticket_id,)).fetchone())

    def settle(self, ticket_id: str, *, outcome: str = "completed") -> dict[str, Any]:
        return self._transition(
            ticket_id, allowed={TICKET_READY, TICKET_ACTIVE, TICKET_PAUSED, TICKET_EXPIRED},
            target=TICKET_SETTLED,
            extra={"settled_at": _now(), "pause_reason": str(outcome or "completed")[:200]},
        )

    # -- settlement outbox ---------------------------------------------------

    def queue_settlement(self, ticket_id: str, *, outcome: str = "completed") -> dict[str, Any]:
        """Record a settlement that still needs an ACK (ZCode settle/outbox)."""
        ticket = self.get(ticket_id)
        if ticket is None:
            raise TicketNotFoundError(ticket_id)
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO offpeak_settlement_outbox(ticket_id,task_id,outcome,state,attempts,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(ticket_id) DO UPDATE SET outcome=excluded.outcome, "
                "state='pending', updated_at=excluded.updated_at",
                (ticket_id, str(ticket["task_id"]), str(outcome or "completed")[:200],
                 "pending", 0, now, now),
            )
        return self.settlement(ticket_id)  # type: ignore[return-value]

    def settle_and_queue(self, ticket_id: str, *, outcome: str = "completed") -> dict[str, Any]:
        """Settle locally and enqueue the ACK outbox row in one operator call."""
        ticket = self.settle(ticket_id, outcome=outcome)
        row = self.queue_settlement(ticket_id, outcome=outcome)
        return {"ticket": ticket, "settlement": row}

    def settlement(self, ticket_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM offpeak_settlement_outbox WHERE ticket_id=?", (ticket_id,),
            ).fetchone()
        return _row(row)

    def list_settlements(self, *, state: str = "") -> list[dict[str, Any]]:
        query = "SELECT * FROM offpeak_settlement_outbox"
        params: tuple[Any, ...] = ()
        if state:
            query += " WHERE state=?"
            params = (state,)
        query += " ORDER BY created_at"
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, params).fetchall()
        return [_row(row) or {} for row in rows]

    def ack_settlement(self, ticket_id: str) -> dict[str, Any]:
        """Acknowledge one settlement after the caller's delivery sink accepted it."""
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE offpeak_settlement_outbox SET state='acked',updated_at=? WHERE ticket_id=?",
                (now, ticket_id),
            )
            if cursor.rowcount != 1:
                raise TicketNotFoundError(ticket_id)
        return self.settlement(ticket_id)  # type: ignore[return-value]

    def fail_settlement(self, ticket_id: str, error: str = "") -> dict[str, Any]:
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE offpeak_settlement_outbox SET state='failed',attempts=attempts+1,"
                "last_error=?,updated_at=? WHERE ticket_id=?",
                (str(error or "")[:500], now, ticket_id),
            )
            if cursor.rowcount != 1:
                raise TicketNotFoundError(ticket_id)
        return self.settlement(ticket_id)  # type: ignore[return-value]

    def retake(self, task_id: str, *, ttl_seconds: float = 600.0) -> dict[str, Any]:
        """Manual retake: settle/replace the task's old ticket and issue a fresh one."""
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE offpeak_tickets SET status=?,settled_at=?,updated_at=? "
                "WHERE task_id=? AND status IN ('expired','paused')",
                (TICKET_SETTLED, _now(), _now(), task_id),
            )
        return self.issue(task_id, ttl_seconds=ttl_seconds)

    def sweep(self) -> int:
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE offpeak_tickets SET status=?,updated_at=? "
                "WHERE status IN ('ready','active','paused') AND expires_at<=?",
                (TICKET_EXPIRED, now, now),
            )
            return int(cursor.rowcount)

    def _transition(
        self, ticket_id: str, *, allowed: set[str], target: str, extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if target not in TICKET_STATES:
            raise TicketError("invalid ticket state")
        self.sweep()
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM offpeak_tickets WHERE id=?", (ticket_id,)).fetchone()
            if row is None:
                raise TicketNotFoundError(ticket_id)
            if str(row["status"]) not in allowed:
                raise TicketError(f"ticket 当前状态 {row['status']}，不能变为 {target}")
            fields = {"status": target, "updated_at": _now(), **(extra or {})}
            assignments = ", ".join(f"{column}=?" for column in fields)
            db.execute(
                f"UPDATE offpeak_tickets SET {assignments} WHERE id=? AND status=?",
                (*fields.values(), ticket_id, row["status"]),
            )
            return self._view(db.execute("SELECT * FROM offpeak_tickets WHERE id=?", (ticket_id,)).fetchone())

    @staticmethod
    def _view(row: sqlite3.Row | None) -> dict[str, Any]:
        value = dict(row) if row is not None else {}
        value["state"] = value.get("status", "")
        value["queue_position"] = int(value.get("queue_position") or 0)
        value["expires_in"] = max(0.0, float(value.get("expires_at") or 0) - _now())
        value["next_poll_in"] = max(0.0, float(value.get("next_poll_after") or 0) - _now())
        return value

    # -- resident execution -------------------------------------------------

    def register_resident(self, ticket_id: str, *, renewal_id: str = "") -> dict[str, Any]:
        ticket = self.get(ticket_id)
        if ticket is None:
            raise TicketNotFoundError(ticket_id)
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO offpeak_residents(ticket_id,task_id,renewal_id,state,detail,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(ticket_id) DO UPDATE SET "
                "renewal_id=excluded.renewal_id, state=excluded.state, detail=excluded.detail, "
                "updated_at=excluded.updated_at",
                (ticket_id, ticket["task_id"], renewal_id or ticket.get("renewal_id") or "",
                 "resident", "", now),
            )
        return self.resident(ticket_id)  # type: ignore[return-value]

    def resident(self, ticket_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM offpeak_residents WHERE ticket_id=?", (ticket_id,)).fetchone()
        return _row(row)

    def list_residents(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM offpeak_residents ORDER BY updated_at DESC").fetchall()
        return [_row(row) or {} for row in rows]

    def resident_event(self, ticket_id: str, event: str, *, detail: str = "") -> dict[str, Any]:
        """Apply one resident handoff event; returns the resident row (+ new ticket)."""
        current = self.resident(ticket_id)
        ticket = self.get(ticket_id)
        if ticket is None:
            raise TicketNotFoundError(ticket_id)
        event = str(event or "").strip().lower()
        if event == "ticket_needed":
            # Ticket replacement handoff: retire the ticket currently governing
            # the resident (its renewal if any), then issue a fresh one for the
            # same task.  Without settling the old ticket the concurrency cap
            # would count it forever and every renewal would reuse it.
            current = self.resident(ticket_id)
            old_ticket_id = str((current or {}).get("renewal_id") or ticket_id)
            try:
                self.settle(old_ticket_id, outcome="ticket-renewal")
            except (TicketError, TicketNotFoundError):
                pass
            replacement = self.issue(str(ticket["task_id"]))
            with self._lock, sqlite3.connect(self.path) as db:
                db.execute(
                    "UPDATE offpeak_residents SET state='resident',renewal_id=?,detail=?,updated_at=? "
                    "WHERE ticket_id=?",
                    (replacement["id"], detail or "ticket renewed", _stamp(), ticket_id),
                )
            return {"resident": self.resident(ticket_id), "ticket": replacement}
        if event == "user_takeover":
            with self._lock, sqlite3.connect(self.path) as db:
                db.execute(
                    "UPDATE offpeak_residents SET state='user_takeover',detail=?,updated_at=? WHERE ticket_id=?",
                    (detail or "user took over", _stamp(), ticket_id),
                )
            try:
                self.pause(ticket_id, reason="user-takeover")
            except TicketError:
                pass
            return {"resident": self.resident(ticket_id), "ticket": self.get(ticket_id)}
        if event == "ticket_released":
            state = "ticket_released"
        elif event == "completed":
            state = "completed"
        else:
            raise TicketError(f"未知的 resident 事件: {event!r}")
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE offpeak_residents SET state=?,detail=?,updated_at=? WHERE ticket_id=?",
                (state, detail, _stamp(), ticket_id),
            )
        if event == "completed":
            try:
                self.settle(ticket_id, outcome="resident-completed")
            except TicketError:
                pass
        return {"resident": self.resident(ticket_id), "ticket": self.get(ticket_id)}

    # -- UI projection -------------------------------------------------------

    def snapshot(self, task_ids: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
        """One joined view for the off-peak UI: tickets, residents, availability."""
        tickets = self.list(include_terminal=False)
        if task_ids:
            wanted = {str(item) for item in task_ids}
            tickets = [item for item in tickets if str(item.get("task_id")) in wanted]
        residents = {row.get("ticket_id"): row for row in self.list_residents()}
        return {
            "availability": self.availability(),
            "tickets": tickets,
            "residents": residents,
            "settlements": self.list_settlements(state="pending"),
        }


async def _maybe_await(value: Any) -> Any:
    """Call an injected executor hook synchronously or asynchronously."""
    return await value if inspect.isawaitable(value) else value


class ResidentSupervisor:
    """Ticket→executor handoff contract for resident off-peak runs.

    ZCode's resident execution renews a ticket across a long CLI run, hands the
    run over on user takeover, and releases the ticket on completion.  Atlas
    keeps that contract as a supervisor around an injected executor::

        class FakeExecutor:
            async def start(self, task_id, ticket): ...
            def on_user_takeover(self, ticket_id): ...

        supervisor = ResidentSupervisor(store, FakeExecutor())
        await supervisor.start(ticket_id)
        await supervisor.tick()                 # renews near expiry
        await supervisor.handle(ticket_id, "user_takeover")

    No real process is spawned: production injects a CLI/agent launcher, tests
    inject a fake.
    """

    def __init__(
        self, store: OffpeakTicketStore, executor: Any = None, *,
        renew_before_seconds: float = 60.0,
    ) -> None:
        self.store = store
        self.executor = executor
        self.renew_before_seconds = max(1.0, float(renew_before_seconds))
        self._running: set[str] = set()
        self._events: list[dict[str, Any]] = []

    async def _call(self, hook: str, *args: Any, **kwargs: Any) -> Any:
        if self.executor is None:
            return None
        method = getattr(self.executor, hook, None)
        if not callable(method):
            return None
        return await _maybe_await(method(*args, **kwargs))

    async def start(self, ticket_id: str, *, renewal_id: str = "") -> dict[str, Any]:
        """Register a resident and tell the executor which ticket it owns."""
        resident = self.store.register_resident(ticket_id, renewal_id=renewal_id)
        ticket = self.store.get(ticket_id)
        if ticket_id not in self._running:
            self._running.add(ticket_id)
            await self._call("start", str(ticket.get("task_id") if ticket else ""), ticket)
        event = {"event": "started", "ticket_id": ticket_id, "resident": resident,
                 "ticket": ticket}
        self._events.append(event)
        return event

    def _resident(self, ticket_id: str) -> dict[str, Any] | None:
        """Find the stable resident row by original or replacement ticket id."""
        wanted = str(ticket_id)
        for resident in self.store.list_residents():
            if wanted in {str(resident.get("ticket_id")), str(resident.get("renewal_id"))}:
                return resident
        return None

    def _current_ticket(self, resident: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """The ticket that currently governs the resident (renewal wins)."""
        stable = str(resident.get("ticket_id"))
        renewal = str(resident.get("renewal_id") or "")
        ticket = self.store.get(renewal) if renewal else None
        if ticket is None:
            ticket = self.store.get(stable)
        return stable, ticket

    async def tick(self) -> list[dict[str, Any]]:
        """Renew tickets close to expiry and keep one executor per task alive."""
        results: list[dict[str, Any]] = []
        for resident in self.store.list_residents():
            if str(resident.get("state")) != "resident":
                continue
            stable_id, ticket = self._current_ticket(resident)
            if ticket is None:
                continue
            expiring = float(ticket.get("expires_in") or 0) <= self.renew_before_seconds
            if ticket.get("state") in {TICKET_READY, TICKET_ACTIVE} and expiring:
                handoff = self.store.resident_event(
                    stable_id, "ticket_needed", detail="ticket expiring",
                )
                replacement = handoff.get("ticket") or {}
                await self._call(
                    "renew", str(ticket.get("task_id")), replacement, str(ticket.get("id")),
                )
                results.append({
                    "event": "ticket_renewed", "ticket_id": ticket.get("id"),
                    "stable_ticket_id": stable_id,
                    "replacement": replacement, "resident": handoff.get("resident"),
                })
            elif ticket.get("state") == TICKET_EXPIRED:
                handoff = self.store.resident_event(
                    stable_id, "ticket_needed", detail="ticket expired",
                )
                replacement = handoff.get("ticket") or {}
                await self._call(
                    "renew", str(ticket.get("task_id")), replacement, str(ticket.get("id")),
                )
                results.append({
                    "event": "ticket_replaced", "ticket_id": ticket.get("id"),
                    "stable_ticket_id": stable_id,
                    "replacement": replacement, "resident": handoff.get("resident"),
                })
            elif ticket.get("state") == TICKET_PAUSED:
                await self._call("pause", str(ticket.get("id")), str(ticket.get("pause_reason") or ""))
                results.append({"event": "paused", "ticket_id": ticket.get("id")})
        self._events.extend(results)
        return results

    async def handle(self, ticket_id: str, event: str, *, detail: str = "") -> dict[str, Any]:
        """Apply one handoff event to the ledger and the injected executor."""
        if event not in {"user_takeover", "ticket_released", "completed", "ticket_needed"}:
            raise TicketError(f"未知的 resident 事件: {event!r}")
        resident = self._resident(ticket_id)
        stable_id = str(resident.get("ticket_id")) if resident is not None else str(ticket_id)
        result = self.store.resident_event(stable_id, event, detail=detail)
        ticket = result.get("ticket") or {}
        task_id = str(ticket.get("task_id") or "")
        if event == "user_takeover":
            await self._call("on_user_takeover", stable_id)
        elif event == "ticket_released":
            await self._call("on_ticket_released", stable_id)
        elif event == "completed":
            await self._call("stop", stable_id, "completed")
            self._running.discard(stable_id)
        elif event == "ticket_needed":
            await self._call("renew", task_id, result.get("ticket"), stable_id)
        payload = {"event": event, "ticket_id": ticket_id, "stable_ticket_id": stable_id,
                   "resident": result.get("resident"), "ticket": ticket}
        self._events.append(payload)
        return payload

    async def stop(self, ticket_id: str, *, reason: str = "operator") -> dict[str, Any]:
        """Stop an executor and mark the resident ticket released (idempotent)."""
        resident = self._resident(ticket_id)
        stable_id = str(resident.get("ticket_id")) if resident is not None else str(ticket_id)
        if stable_id in self._running:
            await self._call("stop", stable_id, reason)
            self._running.discard(stable_id)
        try:
            result = self.store.resident_event(stable_id, "ticket_released", detail=reason)
        except TicketNotFoundError:
            result = {"resident": None, "ticket": None}
        payload = {"event": "stopped", "ticket_id": stable_id, "reason": reason,
                   **result}
        self._events.append(payload)
        return payload

    def status(self) -> dict[str, Any]:
        return {
            "running": sorted(self._running),
            "residents": self.store.list_residents(),
            "events": self._events[-100:],
            "renew_before_seconds": self.renew_before_seconds,
        }


__all__ = [
    "ERROR_EXPIRED", "ERROR_NOT_FOUND", "ERROR_SETTLED", "OffpeakTicketStore",
    "RESIDENT_STATES", "ResidentSupervisor", "TICKET_STATES", "TicketError",
    "TicketNotFoundError", "TicketUnavailableError",
]
