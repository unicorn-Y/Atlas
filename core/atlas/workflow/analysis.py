"""Static graph projections for a workflow run (ZCode four-graph analysis).

ZCode's dynamic-workflow compiler emits four views before execution: sites
(where work happens), causality (why a node runs), control flow (phases and
exploration frontiers) and hand-offs (parent/subagent edges). Atlas stores the
same facts in :class:`~atlas.workflow.types.WorkflowGraph` and its journal; this
module projects them into JSON for the run panel without changing scheduling.

Every projection is read-only and total: a node without phase/hand-off metadata
simply appears without that association.
"""

from __future__ import annotations

from typing import Any

from .graph import collection_frontier, collection_node_ids, dependencies
from .types import WorkflowGraph

__all__ = ["analyze_workflow_graph"]


def _site_id(node_id: str) -> str:
    return f"site:{node_id}"


def _phase_key(node_phase: str | None) -> str:
    return str(node_phase or "").strip() or "default"


def _node_rows(graph: WorkflowGraph) -> list[dict[str, Any]]:
    return [
        {
            "id": node.id,
            "site_id": _site_id(node.id),
            "title": node.title or node.label or "",
            "goal": node.goal,
            "status": node.status,
            "attempts": node.attempts,
            "phase": _phase_key(node.phase),
            "collection_id": node.collection_id,
            "metadata": dict(node.metadata),
            "error": node.error,
        }
        for node in graph.nodes
    ]


def _causality(graph: WorkflowGraph) -> dict[str, Any]:
    incoming = dependencies(graph)
    phase_by_node = {node.id: _phase_key(node.phase) for node in graph.nodes}
    edges: list[dict[str, Any]] = []
    for node in graph.nodes:
        for parent in incoming.get(node.id, []):
            edges.append({
                "id": f"cause:{parent}->{node.id}",
                "from": parent,
                "to": node.id,
                "kind": "dependency",
                "cross_phase": phase_by_node.get(parent) != phase_by_node.get(node.id),
            })
    for edge in graph.edges:
        if any(item["from"] == edge.from_node and item["to"] == edge.to_node for item in edges):
            continue
        edges.append({
            "id": f"edge:{edge.from_node}->{edge.to_node}",
            "from": edge.from_node,
            "to": edge.to_node,
            "kind": "explicit",
            "cross_phase": phase_by_node.get(edge.from_node) != phase_by_node.get(edge.to_node),
        })
    return {"nodes": _node_rows(graph), "edges": edges}


def _sites(graph: WorkflowGraph) -> dict[str, Any]:
    sites: list[dict[str, Any]] = []
    by_phase: dict[str, list[str]] = {}
    for node in graph.nodes:
        key = _phase_key(node.phase)
        by_phase.setdefault(key, []).append(node.id)
        sites.append({
            "id": _site_id(node.id),
            "node_id": node.id,
            "phase": key,
            "title": node.title or node.label or "",
            "status": node.status,
            "workspace": node.workspace or graph.workspace,
        })
    declared = [
        {
            "id": f"phase-{index + 1}",
            "title": phase.title,
            "detail": phase.detail,
            "status": "declared",
            "sites": list(by_phase.get(phase.title, [])) or list(by_phase.get(f"phase-{index + 1}", [])),
        }
        for index, phase in enumerate(graph.phases)
    ]
    return {"sites": sites, "phases": declared, "kind": graph.kind}


def _control_flow(graph: WorkflowGraph) -> dict[str, Any]:
    collections = []
    for collection in graph.collections:
        members = collection_node_ids(graph, collection)
        collections.append({
            "collection_id": collection.collection_id,
            "explorable": collection.explorable,
            "exhausted": collection.exhausted,
            "members": members,
            "frontier": collection_frontier(graph, collection),
            "frontier_target": collection.frontier_target,
            "status": collection.status,
        })
    outgoing = {edge.from_node for edge in graph.edges}
    terminals = [node.id for node in graph.nodes if node.id not in outgoing]
    return {
        "kind": graph.kind,
        "phases": [
            {"id": f"phase-{index + 1}", "title": phase.title,
             "detail": phase.detail,
             "nodes": [node.id for node in graph.nodes if _phase_key(node.phase) == phase.title]}
            for index, phase in enumerate(graph.phases)
        ],
        "collections": collections,
        "terminal_nodes": terminals,
        "max_attempts": graph.max_attempts,
        "failure_threshold": graph.failure_threshold,
    }


def _hand_offs(graph: WorkflowGraph) -> dict[str, Any]:
    edges: list[dict[str, Any]] = []
    for node in graph.nodes:
        parent = node.metadata.get("parent_node_id")
        subtask = node.metadata.get("subtask_id")
        if isinstance(parent, str) and parent:
            edges.append({
                "id": f"handoff:{parent}->{node.id}",
                "from": parent,
                "to": node.id,
                "kind": "subagent",
                "subtask_id": subtask if isinstance(subtask, str) else None,
            })
    nested = [node.id for node in graph.nodes if isinstance(node.metadata.get("parent_node_id"), str)]
    return {"edges": edges, "nested_nodes": nested}


def analyze_workflow_graph(graph: WorkflowGraph) -> dict[str, Any]:
    """Return the four projections plus a site/instance index."""
    sites = _sites(graph)
    return {
        "graph": {
            "sites": sites,
            "causality": _causality(graph),
            "controlFlow": _control_flow(graph),
            "handOff": _hand_offs(graph),
        },
        "siteIndex": {site["id"]: site["node_id"] for site in sites["sites"]},
    }