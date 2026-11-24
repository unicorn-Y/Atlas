"""Wave 5 W5-2 parity: @file boundaries, instruction layering, compaction, faults.

Covers:
* ``@path`` grammar, workspace boundary and sensitive-path refusals;
* global → project → subdirectory instruction precedence and truncation;
* DSH-aligned tool-result middle pruning, compaction triggers, four anchor
  categories, and ``run.compaction.progress`` stats fields;
* four-way model fault classes (rate_limit / context_overflow / auth_error /
  transient_network) with an injected fake transport and clock.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from atlas.agent.project_instructions import (
    load_layered_instructions,
    load_project_instructions,
    render_instruction_sections,
)
from atlas.engine.kernel.context import (
    ANCHOR_BLOCKERS,
    ANCHOR_DECISIONS,
    ANCHOR_FAILURES,
    ANCHOR_FILES,
    PRUNE_MARKER,
    ContextManager,
    ensure_anchor_sections,
    extract_compaction_anchors,
    extract_file_references,
    resolve_file_references,
)
from atlas.engine.kernel.model_call import (
    FAULT_AUTH,
    FAULT_CONTEXT_OVERFLOW,
    FAULT_RATE_LIMIT,
    FAULT_TRANSIENT_NETWORK,
    ModelCallError,
    classify_fault,
    complete_stream,
)

pytestmark = pytest.mark.unit


# --- @file references -------------------------------------------------------


def test_file_reference_grammar_matches_dsh_tokens() -> None:
    text = (
        "read @src/a.py and @\"docs/my note.md\" then email user@example.com; "
        "again @src/a.py and a directory @src/."
    )
    references = extract_file_references(text)
    assert [(item.path, item.quoted, item.directory) for item in references] == [
        ("src/a.py", False, False),
        ("docs/my note.md", True, False),
        ("src/a.py", False, False),
        ("src/", False, True),
    ]


def test_file_reference_resolution_reads_inside_and_refuses_outside(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.py").write_text("print('inside')\n", encoding="utf-8")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "note.txt").write_text("note body", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside body", encoding="utf-8")

    text = (
        "@inside.py @\"docs/note.txt\" @docs/ @../outside/secret.txt "
        f"@{outside / 'secret.txt'} @inside.py"
    )
    resolution = resolve_file_references(text, workspace)

    assert [item.path for item in resolution.references] == ["inside.py", "docs/note.txt", "docs/"]
    assert resolution.references[2].entries == ("note.txt",)
    assert resolution.duplicates == 1
    codes = {error.code for error in resolution.errors}
    assert codes == {"outside_workspace"}
    assert len(resolution.errors) == 2
    assert resolution.chars_before == len(text)
    assert resolution.chars_after == len(resolution.rendered)
    assert "[File references]" in resolution.rendered
    assert "[File reference errors]" in resolution.rendered

    no_slash = resolve_file_references("@docs", workspace)
    assert no_slash.references == []
    assert [error.code for error in no_slash.errors] == ["not_a_file"]


def test_file_reference_resolution_denies_sensitive_and_large_files(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    (workspace / "config").mkdir()
    (workspace / "config" / "atlas.toml").write_text("api_key='x'\n", encoding="utf-8")
    (workspace / "creds").mkdir()
    (workspace / "creds" / "id_rsa").write_text("key\n", encoding="utf-8")
    (workspace / "big.txt").write_text("x" * 200, encoding="utf-8")
    (workspace / "binary.bin").write_bytes(b"head\x00tail")

    resolution = resolve_file_references(
        "@.env @config/atlas.toml @creds/id_rsa @big.txt @binary.bin",
        workspace,
        max_file_bytes=100,
    )

    codes = {error.path: error.code for error in resolution.errors}
    assert codes == {
        ".env": "sensitive_path",
        "config/atlas.toml": "sensitive_path",
        "creds/id_rsa": "sensitive_path",
        "big.txt": "file_too_large",
        "binary.bin": "binary_file",
    }
    assert resolution.references == []


def test_file_reference_resolution_enforces_total_budget_and_file_count(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for index in range(4):
        (workspace / f"part{index}.txt").write_text("abcd" * 10, encoding="utf-8")

    budget = resolve_file_references(
        "@part0.txt @part1.txt @part2.txt", workspace, max_total_bytes=80,
    )
    assert [item.path for item in budget.references] == ["part0.txt", "part1.txt"]
    assert [error.path for error in budget.errors] == ["part2.txt"]
    assert budget.errors[0].code == "total_budget_exceeded"

    limited = resolve_file_references(
        "@part0.txt @part1.txt @part2.txt", workspace, max_files=1,
    )
    assert [item.path for item in limited.references] == ["part0.txt"]
    assert {error.code for error in limited.errors} == {"too_many_references"}


def test_file_reference_resolution_blocks_symlink_and_junction_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")

    link = workspace / "link"
    linked = False
    try:
        os.symlink(outside, link, target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError):
        if os.name == "nt":
            import subprocess

            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
            )
            linked = result.returncode == 0 and link.exists()
    if not linked:
        pytest.skip("neither symlinks nor junctions can be created here")

    resolution = resolve_file_references("@link/ @link/secret.txt", workspace)
    assert resolution.references == []
    assert [error.code for error in resolution.errors] == [
        "outside_workspace", "outside_workspace",
    ]


# --- layered agent instructions --------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_layered_instructions_order_precedence_dedup_and_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write(home / ".atlas" / "AGENTS.md", "GLOBAL-RULE shared")
    _write(home / ".agents" / "AGENTS.md", "GLOBAL-RULE shared")
    project = home / "repo"
    (project / ".git").mkdir(parents=True)
    _write(project / "AGENTS.md", "PROJECT-RULE")
    nested = project / "pkg" / "deep"
    nested.mkdir(parents=True)
    _write(project / "pkg" / "CLAUDE.md", "PACKAGE-RULE")
    _write(nested / ".atlas" / "rules.md", "LOCAL-RULE")

    sections = load_layered_instructions(nested)

    assert [section["source"] for section in sections] == [
        "global", "project", "subdirectory", "subdirectory",
    ]
    assert [section["depth"] for section in sections] == [0, 1, 2, 3]
    assert [section["precedence"] for section in sections] == [0, 1, 2, 3]
    assert [section["content"] for section in sections] == [
        "GLOBAL-RULE shared", "PROJECT-RULE", "PACKAGE-RULE", "LOCAL-RULE",
    ]
    # Identical content across the two global roots collapses to the earliest.
    assert sum(section["source"] == "global" for section in sections) == 1

    rendered = render_instruction_sections(sections)
    assert rendered.index("Global instructions") < rendered.index("Project instructions")
    assert rendered.index("Project instructions") < rendered.index("Directory instructions")

    # Existing call sites receive the layered chain through the same entry point.
    via_wrapper = load_project_instructions(nested)
    assert [section["path"] for section in via_wrapper] == [section["path"] for section in sections]


def test_layered_instructions_truncate_at_source_and_total_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write(home / ".atlas" / "AGENTS.md", "GLOBAL-LONG-RULE\n")
    project = home / "repo"
    (project / ".git").mkdir(parents=True)
    _write(project / "AGENTS.md", "PROJECT-RULE")

    sections = load_layered_instructions(project, max_bytes=8)
    assert len(sections) == 1
    assert sections[0]["source"] == "global"
    assert sections[0]["truncated"] is True
    assert sections[0]["bytes"] == 8
    assert sections[0]["content"] == "GLOBAL-L"


def test_prepare_materializes_workspace_references_idempotently(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.md").write_text("note body", encoding="utf-8")
    (workspace / ".env").write_text("SECRET=1", encoding="utf-8")
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "please read @note.md but not @.env"},
    ]
    manager = ContextManager()
    result = asyncio.run(manager.prepare(
        history, model_window=200_000, workspace=workspace,
    ))
    content = str(result.messages[-1]["content"])
    assert "[File references]" in content
    assert "note body" in content
    assert "[File reference errors]" in content
    assert "sensitive_path" in content
    assert ".env (sensitive_path)" in content

    again = manager.materialize_file_references(result.messages, workspace=workspace)
    assert again.references == [] and again.errors == []
    assert str(result.messages[-1]["content"]).count("[File references]") == 1


# --- compaction -------------------------------------------------------------


def _compaction_history() -> list[dict[str, object]]:
    history: list[dict[str, object]] = [{"role": "system", "content": "system prompt"}]
    history.append({
        "role": "user",
        "content": "We decided to use the adapter layer. Please rewrite core/a.py",
    })
    history.append({
        "role": "assistant", "content": "",
        "tool_calls": [{
            "id": "call-write", "name": "write_file",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"file_path": "core/a.py", "content": "x"})},
        }],
    })
    history.append({"role": "tool", "tool_call_id": "call-write", "name": "write_file", "content": "ok"})
    history.append({"role": "user", "content": "Deployment is blocked pending approval for the release."})
    history.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "call-term", "name": "terminal",
                        "function": {"name": "terminal", "arguments": "{}"}}],
    })
    history.append({
        "role": "tool", "tool_call_id": "call-term", "name": "terminal",
        "is_error": True, "content": "SyntaxError: invalid syntax",
    })
    for index in range(8):
        history.append({"role": "user", "content": f"turn {index} " + "verbose request " * 30})
        history.append({"role": "assistant", "content": f"answer {index} " + "verbose answer " * 30})
    return history


def test_extract_compaction_anchors_finds_all_four_categories() -> None:
    anchors = extract_compaction_anchors(_compaction_history())
    assert anchors[ANCHOR_DECISIONS] == [
        "We decided to use the adapter layer. Please rewrite core/a.py",
    ]
    assert anchors[ANCHOR_FILES] == ["write_file: core/a.py"]
    assert anchors[ANCHOR_BLOCKERS] == [
        "Deployment is blocked pending approval for the release.",
    ]
    assert anchors[ANCHOR_FAILURES] == ["terminal: SyntaxError: invalid syntax"]


def test_ensure_anchor_sections_appends_missing_headings_only() -> None:
    anchors = {
        ANCHOR_DECISIONS: ["use adapter"], ANCHOR_FILES: [], ANCHOR_BLOCKERS: [],
        ANCHOR_FAILURES: ["boom"],
    }
    first = ensure_anchor_sections("Goal: done", anchors)
    assert "## Confirmed Decisions" in first
    assert "## Modified Files\n- none recorded" in first
    assert "## Pending Approvals / Blockers\n- none recorded" in first
    assert "## Recent Failures\n- boom" in first
    assert ensure_anchor_sections(first, anchors) == first


def test_compaction_summary_preserves_anchor_values_and_stats() -> None:
    history = _compaction_history()
    captured: dict[str, object] = {}

    async def summarize(old, prompt):
        captured["prompt"] = prompt
        captured["old"] = old
        return "Goal: finish the refactor"

    manager = ContextManager()
    result = asyncio.run(manager.prepare(
        history, model_window=200_000, summarize=summarize, force=True,
    ))

    assert result.error is None
    assert result.method == "summary"
    summary = next(str(message.get("content")) for message in result.messages
                   if message.get("role") == "user"
                   and str(message.get("content") or "").startswith("[Conversation continuation summary]"))
    for heading in ("Confirmed Decisions", "Modified Files",
                    "Pending Approvals / Blockers", "Recent Failures"):
        assert heading in summary
    assert "adapter layer" in summary
    assert "core/a.py" in summary
    assert "pending approval" in summary
    assert "SyntaxError" in summary
    assert "Deterministic anchors from history" in str(captured["prompt"])

    event = result.stats_event_data(trigger="pressure", duration_ms=17)
    assert event["phase"] == "summary"
    assert event["before_tokens"] == result.before_tokens
    assert event["after_tokens"] == result.after_tokens
    assert event["tokens_saved"] == result.before_tokens - result.after_tokens
    # The Inspector统计 projection derives shadowedTokens from before-after.
    assert event["before_tokens"] - event["after_tokens"] == event["tokens_saved"]
    assert event["chars_before"] == result.chars_before
    assert event["chars_after"] == result.chars_after
    assert event["chars_before"] > event["chars_after"]
    assert event["duration_ms"] == 17
    assert event["trigger"] == "pressure"
    for key in (ANCHOR_DECISIONS, ANCHOR_FILES, ANCHOR_BLOCKERS, ANCHOR_FAILURES):
        assert event["anchors"][key] == result.anchors[key]


def test_compaction_thresholds_accept_dsh_camel_case_and_validate_retention() -> None:
    manager = ContextManager({
        "context_compaction": {
            "thresholdRatio": 0.5,
            "retainRatio": 0.1,
            "headroomTokens": 100,
            "maxMessages": 40,
        },
    })
    thresholds = manager.thresholds(50_000)
    assert thresholds.max_messages == 40
    # effective = 50_000 - 21_000 output reserve - 100 headroom = 28_900
    assert thresholds.effective_window == 28_900
    assert thresholds.auto_compact == 14_450  # min(28_900-13_000, floor(28_900*0.5))
    with pytest.raises(ValueError, match="retain_ratio"):
        ContextManager({"context_compaction": {"thresholdRatio": 0.5, "retainRatio": 0.5}})


def test_tool_result_pruner_matches_dsh_marker_and_metrics() -> None:
    content = "H" * 4096 + "M" * 5000 + "T" * 1024
    history = [
        {"role": "assistant", "tool_calls": [{"id": "call-1", "name": "Read"}]},
        {"role": "tool", "tool_call_id": "call-1", "name": "Read", "content": content},
    ]
    manager = ContextManager()
    pruned = manager.prune_tool_results(history)
    assert pruned.pruned == 1
    assert pruned.messages[1]["content"].startswith("H" * 4096)
    assert pruned.messages[1]["content"].endswith("T" * 1024)
    assert PRUNE_MARKER in pruned.messages[1]["content"]
    assert pruned.messages[1]["middle_pruned"] is True
    assert pruned.chars_before == len(content)
    assert pruned.chars_after < pruned.chars_before
    assert pruned.tokens_saved > 0
    assert history[1]["content"] == content  # caller's history is untouched.
    assert manager.prune_tool_results(pruned.messages).pruned == 0


def test_compaction_message_count_trigger_prunes_tail_tool_result() -> None:
    huge = "H" * 4096 + "M" * 5000 + "T" * 1024
    history: list[dict[str, object]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call-big", "name": "Read",
                         "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-big", "name": "Read", "content": huge},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "ok"},
    ]
    received: list[list[dict[str, object]]] = []

    async def summarize(old, prompt):
        received.append(old)
        return "Goal: continue"

    manager = ContextManager({
        "context_compaction": {
            "max_messages": len(history),
            "maxMessages": len(history),
            "retain_tokens": 1,
            "threshold_ratio": 0.8,
            "retain_ratio": 0.08,
        },
        "context_keep_messages": 1,
    })
    result = asyncio.run(manager.prepare(
        history, model_window=200_000, summarize=summarize, force=False,
    ))

    assert result.method == "summary"
    assert result.trigger == "message_count"
    assert received, "the message-count trigger must run the summarizer"
    summarized_text = "\n".join(str(message.get("content") or "") for message in received[0])
    assert PRUNE_MARKER in summarized_text
    assert result.chars_after < result.chars_before
    assert result.tokens_saved > 0


# --- model fault classes ----------------------------------------------------


def _chunk(text: str, *, finish_reason: str | None = "stop") -> dict[str, object]:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


def _route(model: str = "primary", *, key: str = "test-key", missing: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        provider="openai", wire_model=model, model=model, model_id=model,
        key=key, base_url="http://isolated.invalid", api_mode="chat_completions",
        capabilities={}, credential_pool=None, missing_credential=missing,
    )


def _http_error(
    status: int, *, message: str = "", headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://isolated.invalid/v1/chat/completions")
    response = httpx.Response(
        status, request=request, headers=headers or {},
        json=body if body is not None else None,
    )
    return httpx.HTTPStatusError(
        f"provider returned {status} {message}",
        request=request, response=response,
    )


class _FakeRouter:
    def __init__(self, routes: dict[str, SimpleNamespace], streams: dict[str, object]) -> None:
        self.routes = routes
        self.streams = streams
        self.streamed_models: list[str] = []

    async def resolve(self, model: str, purpose: str) -> SimpleNamespace:
        return self.routes[model]

    def stream(self, route, messages, **kwargs):
        self.streamed_models.append(route.model)
        behavior = self.streams[route.model]
        return behavior(messages)


def _agent(router: _FakeRouter, *, recovery=None) -> SimpleNamespace:
    agent = SimpleNamespace(_model_router=router)
    if recovery is not None:
        agent.compact_for_context_overflow = recovery
    return agent


def test_route_marks_missing_credential_but_allows_anonymous_local_endpoints() -> None:
    from atlas.models.router import ModelRouter

    remote = ModelRouter._route(
        {"id": "custom"}, "openai", "custom", "https://api.example.invalid", None, None,
        "chat_completions", "conversation",
    )
    local = ModelRouter._route(
        {"id": "local"}, "openai", "local", "http://127.0.0.1:11434/v1", None, None,
        "chat_completions", "conversation",
    )
    assert remote.missing_credential is True
    assert local.missing_credential is False


@pytest.mark.asyncio
async def test_missing_credential_route_fails_fast_before_streaming() -> None:
    route = _route()
    route.key = None
    route.missing_credential = True

    def stream(_messages):  # pragma: no cover - asserted never called
        raise AssertionError("a missing credential must not reach the transport")

    router = _FakeRouter({"primary": route}, {"primary": stream})
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            _agent(router), "primary", [{"role": "user", "content": "hi"}], [],
            max_retries=5,
        )

    assert raised.value.category == "authentication"
    assert raised.value.fault == FAULT_AUTH
    assert router.streamed_models == []


def test_classify_fault_maps_the_four_routing_classes() -> None:
    assert classify_fault("rate_limit", status=429, retryable=True).fault == FAULT_RATE_LIMIT
    assert classify_fault("context_window_exceeded", status=413).fault == FAULT_CONTEXT_OVERFLOW
    assert classify_fault("authentication", status=401).fault == FAULT_AUTH
    assert classify_fault("authentication", status=401).fail_fast is True
    assert classify_fault("connection", retryable=True).fault == FAULT_TRANSIENT_NETWORK
    assert classify_fault("invalid_request", status=400).fault == "fatal"


@pytest.mark.asyncio
async def test_rate_limit_honours_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)
    calls = {"count": 0}

    def stream(_messages):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _http_error(429, headers={"Retry-After": "7"})
        return iter([_chunk("recovered")])

    router = _FakeRouter({"primary": _route()}, {"primary": stream})
    events: list[dict[str, object]] = []
    result = await complete_stream(
        _agent(router), "primary", [{"role": "user", "content": "hi"}], [],
        max_retries=2, on_event=events.append,
    )

    assert result.text == "recovered"
    assert result.attempts == 2
    assert sleeps == [7]
    discarded = next(item for item in events if item["type"] == "attempt_discarded")
    assert discarded["fault"] == FAULT_RATE_LIMIT
    assert discarded["retry"] is True
    assert discarded["retry_delay_s"] == 7


@pytest.mark.asyncio
async def test_long_retry_after_switches_to_fallback_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)

    def primary_stream(_messages):
        raise _http_error(429, headers={"Retry-After": "120"})

    def fallback_stream(_messages):
        return iter([_chunk("fallback answer")])

    router = _FakeRouter(
        {"primary": _route("primary"), "fallback": _route("fallback")},
        {"primary": primary_stream, "fallback": fallback_stream},
    )
    attempts: list[dict[str, object]] = []
    result = await complete_stream(
        _agent(router), "primary", [{"role": "user", "content": "hi"}], [],
        max_retries=2, fallback_models=["fallback"], on_attempt=attempts.append,
    )

    assert result.text == "fallback answer"
    assert result.model == "fallback"
    assert router.streamed_models == ["primary", "fallback"]
    assert sleeps == []
    assert attempts[0]["ok"] is False
    assert attempts[0]["retry"] is False
    assert any(item.get("fallback") is True for item in attempts)


@pytest.mark.asyncio
async def test_auth_error_fails_fast_without_retry_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)

    def primary_stream(_messages):
        raise _http_error(401, message="invalid_api_key")

    def fallback_stream(_messages):
        return iter([_chunk("must not be reached")])

    router = _FakeRouter(
        {"primary": _route("primary"), "fallback": _route("fallback")},
        {"primary": primary_stream, "fallback": fallback_stream},
    )
    events: list[dict[str, object]] = []
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            _agent(router), "primary", [{"role": "user", "content": "hi"}], [],
            max_retries=5, fallback_models=["fallback"], on_event=events.append,
        )

    assert raised.value.category == "authentication"
    assert raised.value.fault == FAULT_AUTH
    assert router.streamed_models == ["primary"]
    assert sleeps == []
    discarded = next(item for item in events if item["type"] == "attempt_discarded")
    assert discarded["retry"] is False
    assert discarded["retry_denied_reason"] == "auth_error_fail_fast"


@pytest.mark.asyncio
async def test_transient_network_retries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)
    monkeypatch.setenv("ATLAS_TRANSIENT_NETWORK_MAX_RETRIES", "2")

    def stream(_messages):
        raise httpx.ReadError("connection reset")

    router = _FakeRouter({"primary": _route()}, {"primary": stream})
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            _agent(router), "primary", [{"role": "user", "content": "hi"}], [],
            max_retries=5,
        )

    assert raised.value.category == "connection"
    assert router.streamed_models == ["primary", "primary", "primary"]
    assert sleeps == [5.0, 10.0]


@pytest.mark.asyncio
async def test_context_overflow_compacts_once_then_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)
    calls = {"count": 0}

    def stream(messages):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _http_error(
                400, body={"error": {"message": "context_length_exceeded: prompt is too long"}},
            )
        assert messages == [{"role": "user", "content": "compacted history"}]
        return iter([_chunk("after compaction")])

    async def recovery():
        return [{"role": "user", "content": "compacted history"}]

    router = _FakeRouter({"primary": _route()}, {"primary": stream})
    events: list[dict[str, object]] = []
    result = await complete_stream(
        _agent(router, recovery=recovery), "primary",
        [{"role": "user", "content": "huge request"}], [],
        max_retries=1, on_event=events.append,
    )

    assert result.text == "after compaction"
    assert result.attempts == 2
    assert sleeps == [0.0]
    discarded = next(item for item in events if item["type"] == "attempt_discarded")
    assert discarded["fault"] == FAULT_CONTEXT_OVERFLOW
    assert discarded["retry"] is True
    assert discarded["retry_kind"] == "context_compaction"
    assert discarded["retry_delay_s"] == 0.0


@pytest.mark.asyncio
async def test_context_overflow_without_recovery_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", fake_sleep)

    def stream(_messages):
        raise _http_error(
            400, body={"error": {"message": "context_length_exceeded: prompt is too long"}},
        )

    router = _FakeRouter({"primary": _route()}, {"primary": stream})
    events: list[dict[str, object]] = []
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            _agent(router), "primary", [{"role": "user", "content": "huge"}], [],
            max_retries=5, on_event=events.append,
        )

    assert raised.value.category == "context_window_exceeded"
    assert raised.value.fault == FAULT_CONTEXT_OVERFLOW
    assert router.streamed_models == ["primary"]
    assert sleeps == []
    discarded = next(item for item in events if item["type"] == "attempt_discarded")
    assert discarded["retry"] is False
    assert discarded["retry_denied_reason"] == "context_overflow_no_recovery"