import asyncio
import base64
import io
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from PIL import Image

from atlas.engine.agent.context_pin import is_pinned, pin_message
from atlas.engine.agent.compaction_enhancements import (
    feasibility,
    micro_compact,
    prepare_compaction,
    shrink_historical_images,
)

pytestmark = pytest.mark.unit


def test_pin_survives_micro_compaction_and_image_shrink():
    pinned = pin_message({"role": "user", "id": "anchor", "content": "keep this"})
    large = Image.new("RGB", (3200, 1800), "navy")
    encoded = io.BytesIO()
    large.save(encoded, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(encoded.getvalue()).decode()
    history = [
        pinned,
        {"role": "tool", "content": "x" * 9000},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data}}]},
    ]
    compacted = micro_compact(history)
    assert any(is_pinned(row) and row["id"] == "anchor" for row in compacted)
    shrunk = shrink_historical_images(compacted, keep_recent=0)
    assert any(row.get("_atlas_images_shrunk") for row in shrunk)
    assert history[1]["content"] == "x" * 9000


def test_real_testclient_processes_pin_microcompact_and_image_shrink():
    image = Image.new("RGB", (3200, 1800), "navy")
    payload = io.BytesIO()
    image.save(payload, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(payload.getvalue()).decode()
    app = FastAPI()

    @app.post("/compact")
    def compact():
        history = [
            {
                "role": "user",
                "id": "anchor",
                "content": "retain",
                "display_metadata": {"pinned": True},
            },
            {"role": "tool", "name": "read_file", "tool_call_id": "old", "content": "x" * 9000},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data}}]},
        ]
        pruned = micro_compact(history)
        result = shrink_historical_images(pruned, keep_recent=0, max_side=1000)
        check = feasibility(130, soft_limit=100, hard_limit=120)
        return {
            "pinned": any(is_pinned(row) for row in result),
            "pruned": any(row.get("middle_pruned") for row in result),
            "shrunk": any(row.get("_atlas_images_shrunk") for row in result),
            "dimensions": Image.open(
                io.BytesIO(
                    base64.b64decode(result[2]["content"][0]["image_url"]["url"].split(",", 1)[1])
                )
            ).size,
            "reason": check.reason,
        }

    with TestClient(app) as client:
        result = client.post("/compact").json()
        assert result == {
            "pinned": True,
            "pruned": True,
            "shrunk": True,
            "dimensions": [1000, 563],
            "reason": "hard_limit",
        }


def test_prepared_compaction_drops_stale_snapshot_without_mutating_owner():
    history = [{"role": "user", "content": "before"}]
    current = [history[0].copy()]

    async def exercise():
        result = await prepare_compaction(
            history,
            lambda snapshot: {"summary": snapshot[0]["content"]},
            current_snapshot=lambda: current,
        )
        assert result == {"summary": "before"}
        current[0]["content"] = "advanced"
        stale = await prepare_compaction(
            history,
            lambda snapshot: {"summary": snapshot[0]["content"]},
            current_snapshot=lambda: current,
        )
        assert stale is None
        assert history[0]["content"] == "before"

    asyncio.run(exercise())
