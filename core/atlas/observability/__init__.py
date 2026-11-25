"""Local observability and cost-efficiency insight engine.

Public surface:

* :func:`snapshot_metrics` — read-only aggregation of the session store.
* :func:`generate_insights` — deterministic efficiency insights.
* :func:`health_report` — combined store/storage/activity/error health.
* :data:`router` — the FastAPI router mounted at ``/api/observability``.

Importing the package has no side effects: no store is opened and no file is
written until a caller asks for a snapshot or report.
"""

from __future__ import annotations

from atlas.observability.health import health_report
from atlas.observability.insights import generate_insights
from atlas.observability.metrics import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    ObservabilityStoreError,
    snapshot_metrics,
    store_probe,
)
from atlas.observability.router import router

__all__ = [
    "DEFAULT_WINDOW_DAYS",
    "MAX_WINDOW_DAYS",
    "ObservabilityStoreError",
    "generate_insights",
    "health_report",
    "router",
    "snapshot_metrics",
    "store_probe",
]
