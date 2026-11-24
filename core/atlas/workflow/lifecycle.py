# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/workflow/lifecycle.ts (Apache-2.0)
"""Pure node-state transitions used by scheduling and crash recovery."""

from __future__ import annotations

from typing import Any

from .types import WorkflowGraph, WorkflowNode


def reconcile_for_resume(
    graph: WorkflowGraph,
    commits: dict[str, dict[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Repair a graph loaded from the journal before a resumed run dispatches.

    Two recoveries happen, in this order:

    1. A node with a **durable commit** is completed from that commit, even if
       the persisted snapshot still says ``active`` (a crash between a node's
       side effect and its snapshot write can leave that shape). This is what
       makes resume idempotent: a committed side effect is never executed
       twice.
    2. An interrupted ``active`` node **without** a commit is reset to pending
       so it can retry; the attempt counter is preserved, and its stable
       idempotency key lets the node itself deduplicate partial side effects.

    Returns ``{"adopted": [...], "repaired": [...]}`` for the resume event.
    """
    commits = commits or {}
    adopted: list[str] = []
    repaired: list[str] = []
    for node in graph.nodes:
        commit = commits.get(node.id)
        if commit is not None:
            node.status = "completed"
            node.error = None
            node.output = commit.get("output")
            metadata = commit.get("metadata")
            node.metadata = dict(metadata) if isinstance(metadata, dict) else {}
            key = str(commit.get("idempotency_key") or "")
            if key:
                node.idempotency_key = key
            adopted.append(node.id)
            continue
        if node.status == "active":
            node.status = "pending"
            node.error = "Recovered after an interrupted workflow run."
            repaired.append(node.id)
    return {"adopted": adopted, "repaired": repaired}


def activate_node(node: WorkflowNode) -> None:
    """Clear the previous error and mark a newly dispatched attempt active."""
    node.status = "active"
    node.error = None


def fail_node(graph: WorkflowGraph, node: WorkflowNode, error: str) -> bool:
    """Record a failed attempt; return true when another attempt remains."""
    node.attempts += 1
    node.error = error
    max_attempts = node.max_attempts if node.max_attempts is not None else graph.max_attempts
    retry = node.attempts < max_attempts
    node.status = "pending" if retry else "failed"
    return retry
