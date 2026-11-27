# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/workflow/scheduler.ts (Apache-2.0)
# Collection scheduling thresholds follow apps/zcode-cli/packages/core/src/workflow/scheduler/collection-planner.ts at the same commit.
"""Bounded DAG scheduling with a durable, ordered observation stream.

``journal.py`` owns ordering and idempotent node commits; this scheduler is the
only runner that advances a graph. Pause, cancel, retry and crash recovery all
pass through the same loop head, so there is no second execution path that could
re-dispatch a node whose side effect is already durably committed.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import time
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from .graph import (
    blocked_nodes,
    ensure_idempotency_keys,
    ordered_ready_nodes,
    validate_graph,
)
from .journal import WorkflowJournal
from .lifecycle import (
    activate_node, downstream_node_ids, fail_node, node_cache_fingerprint,
    reconcile_for_resume,
)
from .node_runner import run_workflow_node
from .observe import WorkflowObserver
from .planner import PlannerCallback, expand_collection
from .types import NodeResult, SubagentRunner, WorkflowGraph, WorkflowNode, WorkflowResult


@dataclass
class _ModelBucket:
    active: int = 0
    capacity: int = 1
    successes: int = 0
    cooldown_until: float = 0.0
    run_queues: dict[str, deque[object]] = field(default_factory=dict)
    round_robin: deque[str] = field(default_factory=deque)


class _ModelRequestGovernor:
    """Process-wide per-model admission with round-robin fairness across runs."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._buckets: dict[str, _ModelBucket] = {}

    @asynccontextmanager
    async def slot(self, model: str, workflow_id: str):
        token = object()
        key = model.strip().casefold() or "default"
        acquired = False
        async with self._condition:
            # The global provider bucket is independent of each run's local
            # max_parallel ceiling. Local scheduling still enforces that
            # compatibility contract before requests reach this shared gate.
            bucket = self._buckets.setdefault(key, _ModelBucket(capacity=4))
            queue = bucket.run_queues.setdefault(workflow_id, deque())
            if not queue:
                bucket.round_robin.append(workflow_id)
            queue.append(token)
            try:
                while True:
                    cooldown = bucket.cooldown_until - time.monotonic()
                    is_turn = bool(bucket.round_robin and bucket.round_robin[0] == workflow_id
                                   and bucket.run_queues.get(workflow_id)
                                   and bucket.run_queues[workflow_id][0] is token)
                    if is_turn and bucket.active < bucket.capacity and cooldown <= 0:
                        bucket.run_queues[workflow_id].popleft()
                        bucket.round_robin.popleft()
                        if bucket.run_queues[workflow_id]:
                            bucket.round_robin.append(workflow_id)
                        else:
                            del bucket.run_queues[workflow_id]
                        bucket.active += 1
                        acquired = True
                        break
                    try:
                        await asyncio.wait_for(self._condition.wait(), timeout=max(0.05, cooldown) if cooldown > 0 else None)
                    except asyncio.TimeoutError:
                        pass
            except BaseException:
                queue = bucket.run_queues.get(workflow_id)
                if queue and token in queue:
                    queue.remove(token)
                    if not queue:
                        bucket.run_queues.pop(workflow_id, None)
                        try:
                            bucket.round_robin.remove(workflow_id)
                        except ValueError:
                            pass
                self._condition.notify_all()
                raise
        success = False
        try:
            yield
            success = True
        finally:
            async with self._condition:
                bucket.active = max(0, bucket.active - 1)
                if success:
                    bucket.successes += 1
                    if bucket.successes >= max(4, bucket.capacity * 2):
                        bucket.capacity = min(16, bucket.capacity + 1)
                        bucket.successes = 0
                self._condition.notify_all()

    async def throttle(self, model: str, *, retry_after: float = 30.0) -> None:
        async with self._condition:
            bucket = self._buckets.get(model.strip().casefold() or "default")
            if bucket is not None:
                bucket.capacity = max(1, bucket.capacity // 2)
                bucket.successes = 0
                bucket.cooldown_until = max(bucket.cooldown_until, time.monotonic() + max(0.1, retry_after))
                self._condition.notify_all()


_MODEL_GOVERNORS: WeakKeyDictionary[Any, _ModelRequestGovernor] = WeakKeyDictionary()


def _model_governor() -> _ModelRequestGovernor:
    """Keep asyncio synchronization objects scoped to their owning event loop."""
    loop = asyncio.get_running_loop()
    governor = _MODEL_GOVERNORS.get(loop)
    if governor is None:
        governor = _ModelRequestGovernor()
        _MODEL_GOVERNORS[loop] = governor
    return governor


async def run_workflow(
    graph: WorkflowGraph,
    runner: SubagentRunner,
    *,
    max_parallel: int,
    on_event: Callable[[dict[str, Any]], Any],
    planner: PlannerCallback | None = None,
    journal: WorkflowJournal | None = None,
    _resume: bool = False,
) -> WorkflowResult:
    """Run a DAG and always stop owned node tasks when the scheduler exits early."""
    active: dict[str, asyncio.Task[tuple[float, NodeResult | None, Exception | None]]] = {}
    try:
        return await _run_workflow_impl(
            graph,
            runner,
            max_parallel=max_parallel,
            on_event=on_event,
            planner=planner,
            journal=journal,
            _resume=_resume,
            _active=active,
        )
    except BaseException:
        tasks = list(active.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _run_workflow_impl(
    graph: WorkflowGraph,
    runner: SubagentRunner,
    *,
    max_parallel: int,
    on_event: Callable[[dict[str, Any]], Any],
    planner: PlannerCallback | None,
    journal: WorkflowJournal | None,
    _resume: bool,
    _active: dict[str, asyncio.Task[tuple[float, NodeResult | None, Exception | None]]] | None = None,
) -> WorkflowResult:
    """Run or resume a DAG, persisting every transition in the dedicated SQLite journal."""
    if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or max_parallel < 1:
        raise ValueError("max_parallel must be at least 1")
    if not graph.workflow_id:
        graph.workflow_id = str(uuid4())
    validate_graph(graph)
    store = journal or WorkflowJournal()
    current, prior_status, pause_requested, created = store.ensure_graph(graph, resume=_resume)
    if prior_status in {"completed", "failed", "cancelled"}:
        return WorkflowResult(current.workflow_id or "", prior_status, current)
    ensure_idempotency_keys(current)
    if pause_requested:
        store.clear_pause_request(current.workflow_id or "")

    workflow_id = current.workflow_id or ""
    observer = WorkflowObserver(store, workflow_id, on_event)
    committed = {} if created else store.node_commits(workflow_id)

    if created:
        await observer.emit(
            current, "workflow_started", message="Workflow started.", status="running"
        )
    else:
        recovered = reconcile_for_resume(current, committed)
        for node_id in recovered["adopted"]:
            commit = committed.get(node_id) or {}
            await observer.emit(
                current,
                "node_adopted",
                node_id=node_id,
                message=f"Node adopted from its durable commit: {node_id}",
                payload={
                    "idempotency_key": commit.get("idempotency_key"),
                    "committed_at": commit.get("committed_at"),
                    "attempt": commit.get("attempt"),
                },
                status="running",
            )
        await observer.emit(
            current,
            "workflow_resumed",
            message=(
                "Workflow resumed from its journal."
                if not recovered["repaired"] and not recovered["adopted"]
                else "Workflow resumed; committed nodes were adopted and interrupted active nodes were reset."
            ),
            payload={
                "adopted_node_ids": recovered["adopted"],
                "repaired_node_ids": recovered["repaired"],
            },
            status="running",
        )

    active = _active if _active is not None else {}
    consecutive_failures = 0
    threshold_reached = False
    emitted_phases: set[str] = set()

    while True:
        if store.cancel_requested(workflow_id):
            return await _cancel_result(current, observer, active)

        # One pause decision for the whole loop head: a requested pause or the
        # failure threshold drains in-flight nodes before settling.
        pause_now = store.pause_requested(workflow_id)
        if pause_now or threshold_reached:
            if active:
                await _collect_completed(active, current, observer, committed, store)
                continue
            reason = "requested" if pause_now else "failure_threshold"
            return await _pause_result(current, observer, reason)

        planners_ran = 0
        if planner is not None:
            planners_ran = await _advance_collections(current, planner, observer)

        # Re-check at the head of the next iteration instead of duplicating the
        # drain-and-pause branch here.
        if store.pause_requested(workflow_id):
            continue

        if _all_settled(current) and _collections_exhausted(current, planner is not None):
            final_status = "failed" if any(node.status == "failed" for node in current.nodes) else "completed"
            await observer.emit(
                current,
                "workflow_completed",
                message="Workflow graph reached a terminal state.",
                payload={
                    "status": final_status,
                    "failed_node_ids": [node.id for node in current.nodes if node.status == "failed"],
                },
                status=final_status,
            )
            return WorkflowResult(workflow_id, final_status, current)

        ready = ordered_ready_nodes(current)
        if planners_ran and not ready and not active and not _all_settled(current):
            continue
        if planners_ran and _all_settled(current) and not _collections_exhausted(current, planner is not None):
            continue
        if await _adopt_committed(ready, current, observer, committed):
            continue
        if await _adopt_cached(ready, current, observer, store):
            continue
        await _emit_phases(ready, current, observer, emitted_phases)
        dispatched = 0
        for node in ready:
            if len(active) >= max_parallel:
                break
            activate_node(node)
            await observer.emit(
                current,
                "node_started",
                node_id=node.id,
                message=f"Node started: {node.title or node.id}",
                payload={
                    "attempt": node.attempts + 1,
                    "owner": node.owner,
                    "files": node.files,
                    "phase": node.phase,
                    "label": node.label,
                    "idempotency_key": node.idempotency_key,
                },
                status="running",
            )
            active[node.id] = asyncio.create_task(_run_node(current, node, runner))
            dispatched += 1
        if dispatched:
            continue

        if active:
            outcomes = await _collect_completed(active, current, observer, committed, store)
            for _, success in outcomes:
                consecutive_failures = 0 if success else consecutive_failures + 1
                if consecutive_failures >= current.failure_threshold:
                    threshold_reached = True
            continue

        # No node can progress and collection expansion did not add work: retain the graph
        # for explicit resume and expose the blocked frontier in the event journal.
        await observer.emit(
            current,
            "workflow_paused",
            message="Workflow paused because pending nodes are blocked or the graph is deadlocked.",
            payload={"reason": "deadlock", "blocked_nodes": blocked_nodes(current)},
            status="paused",
        )
        return WorkflowResult(workflow_id, "paused", current, "Workflow graph is deadlocked.")


def pause_workflow(workflow_id: str, *, journal: WorkflowJournal | None = None) -> None:
    """Request a cooperative pause; in-flight nodes settle before the graph is paused."""
    (journal or WorkflowJournal()).request_pause(workflow_id)


async def resume_workflow(
    workflow_id: str,
    runner: SubagentRunner,
    *,
    max_parallel: int,
    on_event: Callable[[dict[str, Any]], Any],
    planner: PlannerCallback | None = None,
    journal: WorkflowJournal | None = None,
) -> WorkflowResult:
    """Load a journaled graph and continue it through the same scheduler entry point.

    The scheduler itself clears a pending pause request on resume, so this is a
    single delegation rather than a second resume branch.
    """
    store = journal or WorkflowJournal()
    graph = store.load_graph(workflow_id)
    return await run_workflow(
        graph,
        runner,
        max_parallel=max_parallel,
        on_event=on_event,
        planner=planner,
        journal=store,
        _resume=True,
    )


async def _adopt_committed(
    ready: list[WorkflowNode],
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    committed: dict[str, dict[str, Any]],
) -> bool:
    """Complete ready nodes whose side effect already has a durable commit.

    This is the last line of defence before dispatch: even a graph snapshot that
    still lists a committed node as pending cannot cause a second execution.
    """
    adopted = False
    for node in ready:
        commit = committed.get(node.id)
        if commit is None:
            continue
        node.status = "completed"
        node.error = None
        node.output = commit.get("output")
        metadata = commit.get("metadata")
        node.metadata = dict(metadata) if isinstance(metadata, dict) else {}
        await observer.emit(
            graph,
            "node_adopted",
            node_id=node.id,
            message=f"Node adopted from its durable commit: {node.title or node.id}",
            payload={
                "idempotency_key": node.idempotency_key,
                "committed_at": commit.get("committed_at"),
                "attempt": commit.get("attempt"),
            },
            status="running",
        )
        adopted = True
    return adopted


async def _adopt_cached(
    ready: list[WorkflowNode],
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    store: WorkflowJournal,
) -> bool:
    """Reuse a side-effect-free result previously marked cacheable by its runner."""
    adopted = False
    for node in ready:
        key = node_cache_fingerprint(graph, node)
        cached = store.cached_node(graph.workspace, key)
        if cached is None:
            continue
        node.status = "completed"
        node.output = cached.get("output")
        node.error = None
        metadata = dict(cached.get("metadata") or {})
        metadata["cache_reused"] = True
        node.metadata = metadata
        commit = {
            "node_id": node.id,
            "idempotency_key": node.idempotency_key,
            "attempt": node.attempts,
            "output": node.output,
            "metadata": metadata,
        }
        await observer.emit(
            graph, "node_completed", node_id=node.id,
            message=f"Node reused from workflow cache: {node.title or node.id}",
            payload={"metadata": metadata, "cache_reused": True,
                     "idempotency_key": node.idempotency_key},
            status="running", node_commit=commit,
        )
        adopted = True
    return adopted


async def _emit_phases(
    ready: list[WorkflowNode],
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    emitted: set[str],
) -> None:
    """Announce each PTC phase once, before its first node starts."""
    by_title = {phase.title: phase for phase in graph.phases}
    for node in ready:
        title = node.phase
        if not title or title in emitted:
            continue
        emitted.add(title)
        phase = by_title.get(title)
        await observer.emit(
            graph,
            "workflow_phase",
            message=f"Phase started: {title}",
            payload={
                "title": title,
                "detail": getattr(phase, "detail", None),
                "provider": getattr(phase, "provider", None),
                "model": getattr(phase, "model", None),
            },
            status="running",
        )


async def _collect_completed(
    active: dict[str, asyncio.Task[tuple[float, NodeResult | None, Exception | None]]],
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    committed: dict[str, dict[str, Any]],
    store: WorkflowJournal,
) -> list[tuple[str, bool]]:
    done, _ = await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
    outcomes: list[tuple[str, bool]] = []
    node_by_id = {node.id: node for node in graph.nodes}
    for task in sorted(done, key=lambda item: item.result()[0]):
        node_id = next(key for key, value in active.items() if value is task)
        del active[node_id]
        node = node_by_id[node_id]
        try:
            _, result, error = task.result()
            if error is not None:
                raise error
            if result is None:
                raise RuntimeError("Subagent runner returned no node result")
        except (
            OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            ImportError, AssertionError,
        ) as exc:
            retry = fail_node(graph, node, str(exc) or exc.__class__.__name__)
            await observer.emit(
                graph,
                "node_failed",
                node_id=node.id,
                message=node.error or "Node failed.",
                payload={
                    "attempt": node.attempts,
                    "retry": retry,
                    "idempotency_key": node.idempotency_key,
                },
                status="running",
            )
            outcomes.append((node_id, False))
        else:
            node.status = "completed"
            node.error = None
            node.output = result.response
            node.metadata = dict(result.metadata or {})
            if node.metadata.get("workspace_write"):
                descendants = downstream_node_ids(graph, node.id)
                store.invalidate_node_cache(
                    graph.workspace,
                    {node_cache_fingerprint(graph, item) for item in graph.nodes if item.id in descendants},
                )
            else:
                store.cache_node(
                    graph.workspace, node_cache_fingerprint(graph, node),
                    result.response, node.metadata,
                )
            commit = {
                "node_id": node.id,
                "idempotency_key": node.idempotency_key,
                "attempt": node.attempts,
                "output": result.response,
                "metadata": node.metadata,
            }
            await observer.emit(
                graph,
                "node_completed",
                node_id=node.id,
                message=f"Node completed: {node.title or node.id}",
                payload={
                    "model": result.model,
                    "metadata": node.metadata,
                    "idempotency_key": node.idempotency_key,
                },
                status="running",
                node_commit=commit,
            )
            committed[node.id] = {
                **commit,
                "committed_at": "",
            }
            outcomes.append((node_id, True))
    return outcomes


async def _run_node(
    graph: WorkflowGraph,
    node: WorkflowNode,
    runner: SubagentRunner,
) -> tuple[float, NodeResult | None, Exception | None]:
    loop = asyncio.get_running_loop()
    model = node.model or graph.model or "default"
    try:
        async with _model_governor().slot(model, graph.workflow_id or ""):
            result = await run_workflow_node(graph, node, runner)
        return loop.time(), result, None
    except (
        OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
        ImportError, AssertionError,
    ) as exc:
        message = str(exc).casefold()
        if "429" in message or "rate limit" in message or "too many requests" in message:
            await _model_governor().throttle(model)
        elif any(marker in message for marker in ("timeout", "temporarily", "unavailable", "reset")):
            await _model_governor().throttle(model, retry_after=2.0)
        return loop.time(), None, exc


async def _advance_collections(
    graph: WorkflowGraph,
    planner: PlannerCallback,
    observer: WorkflowObserver,
) -> int:
    from .graph import collection_frontier, collection_node_ids

    by_id = {node.id: node for node in graph.nodes}
    planners_ran = 0
    for collection in graph.collections:
        if not collection.explorable or collection.exhausted or collection.status == "exhausted":
            continue
        node_ids = collection_node_ids(graph, collection)
        frontier = collection_frontier(graph, collection)
        unseen = [
            node_id for node_id in node_ids
            if node_id in by_id and by_id[node_id].status == "completed" and node_id not in collection.analyzed_node_ids
        ]
        if frontier > 0 and collection.planner_runs == 0 and not collection.analyzed_node_ids and not unseen:
            collection.status = "active"
            continue
        if frontier >= collection.frontier_target and not unseen:
            collection.status = "active"
            continue
        if collection.planner_runs >= collection.max_planner_runs or collection.error_count >= collection.max_consecutive_errors:
            collection.exhausted = True
            collection.status = "exhausted"
            await observer.emit(
                graph,
                "collection_exhausted",
                payload={
                    "collection_id": collection.collection_id,
                    "reason": "planner_limit" if collection.planner_runs >= collection.max_planner_runs else "planner_error_threshold",
                },
            )
            continue

        collection.planner_runs += 1
        planners_ran += 1
        await observer.emit(
            graph,
            "planner_started",
            payload={
                "collection_id": collection.collection_id,
                "frontier": frontier,
                "planner_runs": collection.planner_runs,
                "unseen_completions": unseen,
            },
        )
        try:
            added_ids = await expand_collection(
                graph,
                collection,
                call_model=planner,
                unseen_completions=unseen,
            )
        except (
            OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            ImportError, AssertionError,
        ) as exc:
            collection.error_count += 1
            collection.exhausted = collection.error_count >= collection.max_consecutive_errors
            collection.status = "exhausted" if collection.exhausted else "draining"
            await observer.emit(
                graph,
                "planner_failed",
                message=str(exc),
                payload={
                    "collection_id": collection.collection_id,
                    "error_count": collection.error_count,
                    "exhausted": collection.exhausted,
                },
            )
            continue
        await observer.emit(
            graph,
            "planner_completed",
            payload={
                "collection_id": collection.collection_id,
                "added_node_ids": added_ids,
                "node_count": len(added_ids),
            },
        )
    return planners_ran


def _all_settled(graph: WorkflowGraph) -> bool:
    return all(node.status in {"completed", "failed", "skipped", "cancelled"} for node in graph.nodes)


def _collections_exhausted(graph: WorkflowGraph, has_planner: bool) -> bool:
    if not has_planner:
        return True
    return all(not collection.explorable or collection.exhausted or collection.status == "exhausted" for collection in graph.collections)


async def _cancel_result(
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    active: dict[str, asyncio.Task[tuple[float, NodeResult | None, Exception | None]]],
) -> WorkflowResult:
    for task in active.values():
        if not task.done():
            task.cancel()
    if active:
        await asyncio.gather(*active.values(), return_exceptions=True)
    active.clear()
    for node in graph.nodes:
        if node.status == "active":
            node.status = "cancelled"
    await observer.emit(
        graph,
        "workflow_cancelled",
        message="Workflow stopped by user.",
        status="cancelled",
    )
    return WorkflowResult(graph.workflow_id or "", "cancelled", graph)


async def _pause_result(
    graph: WorkflowGraph,
    observer: WorkflowObserver,
    reason: str,
) -> WorkflowResult:
    await observer.emit(
        graph,
        "workflow_paused",
        message="Workflow paused after active nodes settled.",
        payload={"reason": reason},
        status="paused",
    )
    return WorkflowResult(graph.workflow_id or "", "paused", graph)
