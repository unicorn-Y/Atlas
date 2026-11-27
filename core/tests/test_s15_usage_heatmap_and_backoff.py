from __future__ import annotations

from datetime import UTC, datetime
import inspect

import pytest

from atlas.api.app_services import AppServices
from atlas.api.usage_router import get_usage
from atlas.usage import UsageLedger
from atlas.engine.state.atlas_state_usage import SessionUsageMixin

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_usage_report_includes_model_provider_and_conversation_breakdowns(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    await ledger.init()
    stamp = f"{datetime.now(UTC).date().isoformat()}T12:00:00+00:00"
    await ledger.record(
        run_id="run-a", conversation_id="session-a", subtask_id=None,
        model="provider-a/model-1", started_at=stamp,
        usage={"input_tokens": 100, "output_tokens": 20},
        price={"input": 1, "output": 2},
    )
    await ledger.record(
        run_id="run-b", conversation_id="session-b", subtask_id=None,
        model="provider-b/model-2", started_at=stamp,
        usage={"input_tokens": 50, "output_tokens": 10},
        price={"input": 3, "output": 4},
    )

    result = await get_usage(
        AppServices(usage_ledger=ledger), from_=None, to=None, group_by="day", model=None,
    )

    assert result["totals"]["runs"] == 2
    assert {row["key"] for row in result["by_model"]} == {"provider-a/model-1", "provider-b/model-2"}
    provider_totals = {row["key"]: row for row in result["by_provider"]}
    assert provider_totals["provider-a"]["input_tokens"] == 100
    assert provider_totals["provider-b"]["output_tokens"] == 10
    assert {row["key"] for row in result["by_conversation"]} == {"session-a", "session-b"}
    await ledger.close()


def test_lifetime_usage_totals_include_archived_sessions_by_default() -> None:
    default = inspect.signature(SessionUsageMixin.usage_totals).parameters["include_archived"].default
    assert default is True
