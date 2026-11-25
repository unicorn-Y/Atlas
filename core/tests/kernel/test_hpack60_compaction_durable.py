"""HPACK-60 compaction tests: tail demotion, pre-LLM deterministic drop, durable state, cooldown."""

from __future__ import annotations

import pytest

from atlas.engine.kernel import compaction_durable as cd


def _tool(round_index: int, content: str, *, tool_name: str = "read_file") -> list[dict]:
    call = {"id": f"call-{round_index}", "type": "function",
            "function": {"name": tool_name, "arguments": "{}"}}
    return [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": f"call-{round_index}", "tool_name": tool_name,
         "content": content},
    ]


def _rounds(count: int, size: int = 2000) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": "system"}]
    for index in range(count):
        messages.extend(_tool(index, "x" * size))
    messages.append({"role": "user", "content": "latest"})
    return messages


@pytest.mark.unit
def test_demotion_only_outside_newest_six_rounds():
    messages = _rounds(10)
    demoted_messages, demoted = cd.demote_stale_tail_tool_results(messages, session_id="sess-1")
    assert demoted == 4  # 最新 6 轮保护，较早 4 轮降级
    tool_positions = [index for index, msg in enumerate(messages) if msg["role"] == "tool"]
    for position, tool_index in enumerate(tool_positions):
        original = messages[tool_index]
        updated = demoted_messages[tool_index]
        if position < 4:
            assert updated["content"].startswith("[tool output demoted at compaction — 2,000 chars")
            assert "session_search(session_id='sess-1')" in updated["content"]
        else:
            assert updated["content"] == "x" * 2000
        assert updated["tool_call_id"] == original["tool_call_id"]
        assert updated["tool_name"] == original["tool_name"]
    # assistant 消息与角色序列完全不动。
    assert len(demoted_messages) == len(messages)
    assert [m["role"] for m in demoted_messages] == [m["role"] for m in messages]

    again, again_count = cd.demote_stale_tail_tool_results(demoted_messages, session_id="sess-1")
    assert again_count == 0
    assert again == demoted_messages


@pytest.mark.unit
def test_demotion_threshold_and_tail_start():
    messages = _rounds(8)
    tool_positions = [index for index, msg in enumerate(messages) if msg["role"] == "tool"]
    messages[tool_positions[0]]["content"] = "y" * 1_500
    messages[tool_positions[1]]["content"] = "y" * 1_499
    demoted_messages, demoted = cd.demote_stale_tail_tool_results(messages)
    assert demoted == 1
    assert cd.is_demoted_stub(demoted_messages[tool_positions[0]]["content"])
    assert demoted_messages[tool_positions[1]]["content"] == "y" * 1_499

    # tail_start 之前的内容不归 tail 管。
    untouched, count = cd.demote_stale_tail_tool_results(
        messages, tail_start=tool_positions[0] + 2,
    )
    assert untouched[tool_positions[0]]["content"] == "y" * 1_500
    assert count < demoted + 1


@pytest.mark.unit
def test_durable_state_survives_new_sessiondb_instance(tmp_path):
    from atlas.engine.state.atlas_state import SessionDB

    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("sess-durable", "cli")
        db.patch_session_model_config("sess-durable", {"unrelated": 7})
        governor = cd.load_governor(db, "sess-durable", clock=lambda: 1000.0)
        governor.record_failure()
        governor.record_prellm_skip()
        stored = db.get_session_model_config_value("sess-durable", cd.MODEL_CONFIG_KEY)
        assert stored["failures"] == 1
        assert stored["cooldown_until"] == pytest.approx(1300.0)
        assert stored["deadline"] == pytest.approx(2800.0)
        assert db.get_session_model_config_value("sess-durable", "unrelated") == 7

    with SessionDB(db_path=db_path) as reopened:
        governor = cd.load_governor(reopened, "sess-durable", clock=lambda: 1100.0)
        assert governor.state.failures == 1
        assert governor.state.strikes == 1
        assert governor.state.cooldown_until == pytest.approx(1300.0)
        assert governor.state.deadline == pytest.approx(2800.0)
        assert governor.state.prellm_skips == 1
        decision = governor.should_skip_llm(middle_tokens=10_000, threshold_tokens=20_000)
        assert decision.skip is True and decision.reason == "cooldown"
        governor.record_success()
        assert reopened.get_session_model_config_value(
            "sess-durable", cd.MODEL_CONFIG_KEY,
        )["failures"] == 0


@pytest.mark.unit
def test_cooldown_expiry_and_probe_window_with_injected_clock():
    clock = {"now": 1_000.0}
    governor = cd.CompactionGovernor(
        clock=lambda: clock["now"], cooldown_seconds=60.0, deadline_seconds=600.0,
    )
    governor.record_failure()
    assert governor.in_cooldown() is True
    assert governor.should_skip_llm(5_000, 10_000).reason == "cooldown"

    clock["now"] = 1_061.0  # 冷却过期、死线未到：中段够大就不再跳过
    assert governor.in_cooldown() is False
    assert governor.should_skip_llm(5_000, 10_000).skip is False
    struck = governor.should_skip_llm(500, 10_000)
    assert struck.skip is True and struck.reason == "failure_strike" and struck.deterministic

    clock["now"] = 1_601.0  # 死线已到：给一次探测窗口
    assert governor.probe_due() is True
    assert governor.should_skip_llm(500, 10_000).skip is False

    for _ in range(cd.DEFAULT_MAX_FAILURES):
        governor.record_failure(now=2_000.0)
    clock["now"] = 2_001.0
    assert governor.should_skip_llm(9_999, 10_000).reason == "circuit_breaker"
    governor.record_success()
    assert governor.state.failures == 0 and governor.state.strikes == 0
    assert governor.in_cooldown() is False


@pytest.mark.unit
async def test_deterministic_delete_skips_the_completer():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "second question"},
        {"role": "assistant", "content": "second answer"},
        {"role": "user", "content": "latest"},
    ]
    calls = {"count": 0}

    async def summarize() -> str:
        calls["count"] += 1
        raise AssertionError("pre-LLM 跳过路径不应调用摘要模型")

    governor = cd.CompactionGovernor(state=cd.CompactionState(strikes=1))
    outcome = await cd.run_prellm_pass(
        messages, governor=governor, middle_tokens=200, threshold_tokens=20_000,
        summarize=summarize, keep_recent_turns=1,
    )
    assert calls["count"] == 0
    assert outcome.skipped is True and outcome.reason == "failure_strike"
    assert outcome.summary is None
    result = outcome.deterministic
    assert result is not None
    assert result.removed_messages > 0
    assert [m["role"] for m in result.messages] == ["system", "system", "user"]
    assert result.messages[-1]["content"] == "latest"
    assert governor.state.prellm_skips == 1


@pytest.mark.unit
async def test_prellm_pass_calls_summarize_when_not_skipping():
    messages = [{"role": "user", "content": "only"}]

    async def summarize() -> str:
        return "a summary"

    governor = cd.CompactionGovernor()
    outcome = await cd.run_prellm_pass(
        messages, governor=governor, middle_tokens=9_000, threshold_tokens=10_000,
        summarize=summarize,
    )
    assert outcome.skipped is False and outcome.summary == "a summary"
    assert governor.state.failures == 0

    async def empty() -> str:
        return ""

    failed = await cd.run_prellm_pass(
        messages, governor=governor, middle_tokens=9_000, threshold_tokens=10_000,
        summarize=empty,
    )
    assert failed.summary is None and failed.reason == "summary_empty"
    assert governor.state.failures == 1 and governor.in_cooldown() is True


@pytest.mark.unit
def test_deterministic_drop_keeps_tool_pairs_and_system_prefix():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "old result"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "content": "late result"},
    ]
    result = cd.deterministic_drop(messages, keep_recent_turns=1)
    assert result.removed_messages == 3
    assert result.messages[0] == {"role": "system", "content": "system"}
    assert result.messages[1]["role"] == "system" and "确定性" in result.messages[1]["content"]
    roles = [m["role"] for m in result.messages]
    call_ids = {
        call["id"] for message in result.messages
        for call in message.get("tool_calls") or []
    }
    for message in result.messages:
        if message["role"] == "tool":
            assert message["tool_call_id"] in call_ids  # 没有孤儿 tool 结果
    assert roles.count("tool") == 1
    assert any(m.get("content") == "second" for m in result.messages)
    assert any(m.get("content") == "late result" for m in result.messages)

    untouched = cd.deterministic_drop(messages, keep_recent_turns=5)
    assert untouched.removed_messages == 0
    assert untouched.messages == messages
