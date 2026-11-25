"""Cold-window proactive prune hook using Atlas ContextManager's canonical pruner."""

from typing import Any, Sequence


def maybe_proactive_prune(
    context_manager: Any,
    history: Sequence[dict[str, Any]],
    *,
    clock: Any,
    session_id: str,
    route: tuple[str, str, str],
    generation: int,
    token_count: int,
    threshold_tokens: int,
) -> Any | None:
    """At a cold/unknown edge, prune once budget pressure warrants it; no model request is made."""
    if token_count < max(1, int(threshold_tokens)) or not clock.idle_edge(
        session_id, route, generation
    ):
        return None
    return context_manager.prune_tool_results(history)
