"""Per-session prompt-cache lifecycle gates built on the Atlas request path.

This package records advisory cache windows; it does not own prompts, routes, or a
second request client. Callers pass the resolved Atlas route and context generation.
"""

from .cache_clock import CacheClock, CacheWindow, context_generation
from .route_learner import RouteLearner
from .lifecycle import PromptCacheLifecycle, lifecycle_for
from .proactive_prune import maybe_proactive_prune

__all__ = [
    "CacheClock",
    "CacheWindow",
    "context_generation",
    "RouteLearner",
    "PromptCacheLifecycle",
    "lifecycle_for",
    "maybe_proactive_prune",
]
