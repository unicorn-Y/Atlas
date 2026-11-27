# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/workflow/lifecycle.ts (Apache-2.0)
"""Pure node-state transitions used by scheduling and crash recovery."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .types import WorkflowGraph, WorkflowNode


def node_cache_fingerprint(graph: WorkflowGraph, node: WorkflowNode) -> str:
    """Stable content key for safe cross-run reuse of explicitly cacheable nodes.

    The key deliberately includes workspace and effective model. Script edits
    that change a node's prompt/dependencies therefore miss the old cache.
    """
    value = {
        "workspace": graph.workspace,
        "model": node.model or graph.model,
        "goal": node.goal,
        "context": node.context,
        "prompt": node.prompt,
        "depends_on": sorted(node.depends_on),
        "files": sorted(node.files),
    }
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def downstream_node_ids(graph: WorkflowGraph, node_id: str) -> set[str]:
    """Return transitive successors, used to invalidate cache after workspace writes."""
    children: dict[str, set[str]] = {node.id: set() for node in graph.nodes}
    for node in graph.nodes:
        for parent in node.depends_on:
            children.setdefault(parent, set()).add(node.id)
    for edge in graph.edges:
        children.setdefault(edge.from_node, set()).add(edge.to_node)
    found: set[str] = set()
    pending = list(children.get(node_id, ()))
    while pending:
        current = pending.pop()
        if current in found:
            continue
        found.add(current)
        pending.extend(children.get(current, ()))
    return found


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
