"""Stable wire/storage contracts; persisted timestamps are UTC ISO-8601."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RadarItem:
    source_id: str
    platform: str
    external_id: str
    url: str
    title: str
    id: str = ""
    canonical_url: str = ""
    summary: str = ""
    author: str = ""
    published_at: str = field(default_factory=utcnow)
    fetched_at: str = field(default_factory=utcnow)
    metrics_json: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    cluster_id: str | None = None
    score: float = 0
    priority: str = "P2"
    matched_rules: list[str] = field(default_factory=list)
    is_read: bool = False
    is_starred: bool = False
    is_dismissed: bool = False
    saved_to_cortex: bool = False
    notified_at: str | None = None
    score_reasons: list[str] = field(default_factory=list)
    category: str = ""
    suppressed: bool = False


@dataclass
class RadarSourceConfig:
    id: str
    name: str
    kind: str
    category: str = "AI"
    enabled: bool = True
    poll_interval_sec: int = 900
    config_json: dict[str, Any] = field(default_factory=dict)
    requires_auth: bool = False


@dataclass
class RadarCluster:
    id: str
    title: str
    url: str
    first_seen_at: str
    last_seen_at: str
    platforms: list[str] = field(default_factory=list)
    source_count: int = 0
    item_count: int = 0
    mention_velocity: dict[str, Any] = field(default_factory=dict)
    score: float = 0
    priority: str = "P2"
    score_reasons: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    matched_rules: list[str] = field(default_factory=list)
    category: str = ""
    representative_item_id: str = ""


@dataclass
class SourceHealth:
    source_id: str
    status: str = "new"
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    last_error: str = ""
    consecutive_failures: int = 0
    items_fetched: int = 0


@dataclass
class RadarBrief:
    window_hours: int
    generated_at: str
    mode: str
    points: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RuleGroup:
    name: str
    words: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    cap: str = ""
    weight: int = 1
