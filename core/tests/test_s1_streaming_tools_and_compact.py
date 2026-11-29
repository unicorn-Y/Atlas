from __future__ import annotations

import asyncio

from atlas.engine.kernel.tools import ToolScheduler
from atlas.models.anthropic_wire import SignatureRejectionMemory, build_anthropic_payload
from atlas.models.providers.profile import ProviderProfile
from atlas.models.router import _business_error


def test_tool_scheduler_orders_explicit_dependencies_and_keeps_independent_reads_parallel():
    async def run():
        events: list[str] = []

        async def dispatch(call_id: str, name: str, _args: dict):
            events.append(f"start:{call_id}")
            await asyncio.sleep(0.01)
            events.append(f"end:{call_id}")
            return {"content": "ok", "success": True}

        scheduler = ToolScheduler(dispatch)
        results = await scheduler.run([
            {"id": "dependent", "dependsOn": ["base"], "function": {
                "name": "read_file", "arguments": "{}",
            }},
            {"id": "other", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "base", "function": {"name": "read_file", "arguments": "{}"}},
        ])
        # Tool result rows retain model order even though dispatch is sorted.
        assert [item.call_id for item in results] == ["dependent", "other", "base"]
        assert events.index("end:base") < events.index("start:dependent")

    asyncio.run(run())


def test_profile_parameter_mappings_support_custom_targets_and_value_tables():
    profile = ProviderProfile(id="test", parameter_mappings={
        "reasoning_effort": {"target": "think_level", "values": {"high": "deep"}},
        "max_output_tokens": "max_tokens",
    })
    mapped = profile.apply_parameter_mappings(
        {"temperature": 0.2}, source_values={
            "reasoning_effort": "high", "max_output_tokens": 12,
        },
    )
    assert mapped == {"temperature": 0.2, "think_level": "deep", "max_tokens": 12}


def test_tool_scheduler_drains_prefetched_read_without_dispatching_it_twice():
    async def run():
        dispatched: list[str] = []

        async def dispatch(call_id: str, _name: str, _args: dict):
            dispatched.append(call_id)
            return {"content": "already read", "success": True}

        scheduler = ToolScheduler(dispatch)
        call = {"id": "read-1", "function": {"name": "read_file", "arguments": "{}"}}
        prefetched = asyncio.create_task(scheduler._execute(call))
        result = await scheduler.run([call], prefetched={"read-1": prefetched})
        assert result[0].output["content"] == "already read"
        assert dispatched == ["read-1"]

    asyncio.run(run())


def test_rejected_anthropic_reasoning_keeps_a_nonempty_assistant_placeholder():
    memory = SignatureRejectionMemory()
    block = {"type": "thinking", "thinking": "hidden", "signature": "rejected-sig"}
    memory.note_rejection([block])
    payload = build_anthropic_payload(
        "claude-3-7-sonnet", [{"role": "assistant", "content": "", "reasoning_details": [block]}],
        kwargs={"signature_memory": memory},
    )
    assert payload["messages"][-1]["content"] == [{"type": "text", "text": "(Thinking removed)"}]


def test_http_200_business_error_preserves_retry_and_request_metadata():
    error = _business_error(
        {"success": False, "code": 429, "message": "busy"},
        {"retry-after": "2", "x-request-id": "req-123"},
    )
    assert error is not None
    assert str(error) == "busy (request id: req-123)"
    assert error.retry_after == "2"
    assert error.request_id == "req-123"


def test_http_200_provider_code_business_error_is_detected():
    error = _business_error({
        "success": True,
        "providerCode": "1302",
        "providerMessage": "quota exhausted for this model",
    })
    assert error is not None
    assert error.provider_code == "1302"
    assert "quota exhausted" in str(error)

    nested = _business_error({"error": {"code": 0, "providerCode": 1001, "message": "bad key"}})
    assert nested is not None
    assert nested.provider_code == "1001"
    assert str(nested) == "bad key"
