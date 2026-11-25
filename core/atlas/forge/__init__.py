"""Unified GitHub/GitLab forge access, review queue and deterministic AutoReview.

Public surface:
- :class:`ForgeProvider`, :class:`GitHubProvider`, :class:`GitLabProvider`
- :class:`ReviewQueue` with draft/cancel/busy/conflict/publish transitions
- :class:`AutoReviewEngine` producing structured findings from a PR/MR diff
- :class:`ForgeService` as the single provider + queue dispatch point
"""
from atlas.forge.auto_review import (
    DEFAULT_RULES,
    SEVERITIES,
    AutoReviewEngine,
    AutoReviewResult,
    AutoReviewRule,
    analyze_diff,
    findings_to_comments,
    iter_added_lines,
)
from atlas.forge.errors import ForgeError, ForgeErrorCode
from atlas.forge.github import GitHubProvider
from atlas.forge.gitlab import GitLabProvider
from atlas.forge.models import (
    ChangeRequestRef,
    ChangeRequestSnapshot,
    ForgeLineComment,
    ForgeRepository,
    PublicationReceipt,
    PublishRequest,
    ReviewEvent,
    ReviewFinding,
)
from atlas.forge.provider import BaseForgeProvider, ForgeProvider, ForgeRegistry
from atlas.forge.queue import (
    ReviewItemState,
    ReviewQueue,
    ReviewQueueItem,
    ReviewQueueState,
)
from atlas.forge.service import (
    ForgeService,
    default_forge_service,
    set_default_forge_service,
)
from atlas.forge.transport import (
    HttpResponse,
    HttpTransport,
    StandardHttpTransport,
)

__all__ = [
    "DEFAULT_RULES",
    "SEVERITIES",
    "AutoReviewEngine",
    "AutoReviewResult",
    "AutoReviewRule",
    "BaseForgeProvider",
    "ChangeRequestRef",
    "ChangeRequestSnapshot",
    "ForgeError",
    "ForgeErrorCode",
    "ForgeLineComment",
    "ForgeProvider",
    "ForgeRegistry",
    "ForgeRepository",
    "ForgeService",
    "GitHubProvider",
    "GitLabProvider",
    "HttpResponse",
    "HttpTransport",
    "PublicationReceipt",
    "PublishRequest",
    "ReviewEvent",
    "ReviewFinding",
    "ReviewItemState",
    "ReviewQueue",
    "ReviewQueueItem",
    "ReviewQueueState",
    "StandardHttpTransport",
    "analyze_diff",
    "default_forge_service",
    "findings_to_comments",
    "iter_added_lines",
    "set_default_forge_service",
]
