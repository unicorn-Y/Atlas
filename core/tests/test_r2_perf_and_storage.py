"""R2-2 regressions: SQLite WAL, O(N) clipping, stream fallbacks and memory-page consistency."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from atlas.memory import MemoryStore
from atlas.memory.library.queue import TurnQueue
from atlas.memory.library.store import (
    Entry,
    MemoryStore as LibraryStore,
    MemoryWriteConflict,
    Page,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- SQLite WAL


@pytest.mark.asyncio
async def test_atlas_memory_database_opens_in_wal_mode_with_busy_timeout(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "atlas.sqlite3")
    await store.init()
    try:
        journal = await store._db.execute("PRAGMA journal_mode")
        row = await journal.fetchone()
        assert str(row[0]).lower() == "wal"
        busy = await store._db.execute("PRAGMA busy_timeout")
        assert int((await busy.fetchone())[0]) == 5000
    finally:
        await store.close()


# --------------------------------------------------------------------------- context clipping


def test_clip_tool_result_truncates_large_cjk_text_in_linear_time(tmp_path: Path) -> None:
    from atlas.engine.kernel.context import ContextManager

    manager = ContextManager({
        "tool_result_limits": {"max_chars": 50_000, "max_tokens": 100_000},
    }, output_dir=tmp_path)
    # Skip the spill-file write: this test measures the truncation algorithm.
    manager._output_ref = lambda message, content: "spill://r2-test"  # type: ignore[method-assign]
    text = "汉" * 400_000  # 1.2 MB of UTF-8, every char outside ASCII

    started = time.perf_counter()
    clip = manager.clip_tool_result(text, tool_name="read_file")
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert elapsed_ms < 50, f"clip_tool_result took {elapsed_ms:.1f}ms"
    assert clip.output_ref == "spill://r2-test"
    assert clip.original_bytes == len(text.encode("utf-8"))
    assert clip.clipped_bytes <= 400_000  # max_tokens * BYTES_PER_TOKEN
    assert clip.clipped_bytes < clip.original_bytes
    # The preview preserves a head and a tail; invalid boundary bytes are dropped,
    # never re-encoded into a replacement character.
    assert "汉" in clip.content
    assert "\ufffd" not in clip.content
    assert "[Tool output truncated;" in clip.content


# --------------------------------------------------------------------------- model_call


def _route(model: str, *, provider: str = "openai", base_url: str = "https://a.invalid") -> SimpleNamespace:
    return SimpleNamespace(
        provider=provider, wire_model=model, model=model, model_id=model,
        key="test-key", base_url=base_url, api_mode="chat_completions",
        capabilities={}, credential_pool=None, missing_credential=False,
    )


def _chunk(text: str) -> dict[str, object]:
    return {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}


def _http_error(status: int, message: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://a.invalid/v1/chat/completions")
    response = httpx.Response(status, request=request, json={"error": {"message": message}})
    return httpx.HTTPStatusError(message, request=request, response=response)


class _FakeRouter:
    def __init__(self, routes: dict[str, SimpleNamespace], behaviors: dict[str, object]) -> None:
        self.routes = routes
        self.behaviors = behaviors
        self.streamed: list[str] = []
        self.kwargs: list[dict[str, object]] = []

    async def resolve(self, model: str, purpose: str) -> SimpleNamespace:
        return self.routes[model]

    def stream(self, route: SimpleNamespace, messages: list[dict[str, object]], **kwargs: object):
        self.streamed.append(str(route.model))
        self.kwargs.append(dict(kwargs))
        return self.behaviors[str(route.model)](messages)


@pytest.mark.asyncio
async def test_stream_options_compat_retry_really_drops_the_field() -> None:
    from atlas.engine.kernel.model_call import complete_stream

    attempts = {"count": 0}

    def behavior(messages: list[dict[str, object]]):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise _http_error(400, "stream_options is an unexpected extra field")
        return iter([_chunk("recovered")])

    router = _FakeRouter({"primary": _route("primary")}, {"primary": behavior})
    agent = SimpleNamespace(_model_router=router)
    result = await complete_stream(
        agent, "primary", [{"role": "user", "content": "hi"}], [], max_retries=1,
    )

    assert result.text == "recovered"
    assert attempts["count"] == 2
    assert router.kwargs[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in router.kwargs[1], (
        "the compatibility downgrade was rebuilt inside the retry loop, so it never reached the provider"
    )


@pytest.mark.asyncio
async def test_auth_failure_skips_current_provider_but_reaches_another_provider() -> None:
    from atlas.engine.kernel.model_call import complete_stream

    def auth_failure(_messages: list[dict[str, object]]):
        raise _http_error(401, "invalid_api_key")

    def healthy(_messages: list[dict[str, object]]):
        return iter([_chunk("from fallback provider")])

    router = _FakeRouter(
        {
            "primary": _route("primary", provider="provider-a", base_url="https://a.invalid"),
            "fallback": _route("fallback", provider="provider-b", base_url="https://b.invalid"),
        },
        {"primary": auth_failure, "fallback": healthy},
    )
    result = await complete_stream(
        SimpleNamespace(_model_router=router),
        "primary", [{"role": "user", "content": "hi"}], [],
        max_retries=3, fallback_models=["fallback"],
    )

    assert result.text == "from fallback provider"
    assert router.streamed == ["primary", "fallback"]


@pytest.mark.asyncio
async def test_auth_failure_does_not_retry_another_model_on_the_same_provider() -> None:
    from atlas.engine.kernel.model_call import ModelCallError, complete_stream

    def auth_failure(_messages: list[dict[str, object]]):
        raise _http_error(401, "invalid_api_key")

    def must_not_run(_messages: list[dict[str, object]]):
        raise AssertionError("the same provider was retried after a 401")

    router = _FakeRouter(
        {
            "primary": _route("primary", provider="provider-a", base_url="https://a.invalid"),
            "same-provider": _route("same-provider", provider="provider-a", base_url="https://a.invalid"),
        },
        {"primary": auth_failure, "same-provider": must_not_run},
    )
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            SimpleNamespace(_model_router=router),
            "primary", [{"role": "user", "content": "hi"}], [],
            max_retries=3, fallback_models=["same-provider"],
        )

    assert raised.value.category == "authentication"
    assert router.streamed == ["primary"]


def test_classify_error_does_not_treat_request_id_digits_as_429() -> None:
    from atlas.engine.kernel.model_call import classify_error

    category, _retryable, status = classify_error(
        RuntimeError("upstream rejected the request (request_id=142900)")
    )
    assert category != "rate_limit"
    assert status != 429

    category, retryable, status = classify_error(
        RuntimeError("Upstream API error (HTTP 429)")
    )
    assert (category, retryable, status) == ("rate_limit", True, 429)


# --------------------------------------------------------------------------- memory pages


def _project_page() -> Page:
    page = Page(path="事/Atlas.md", title="Atlas")
    page.current.extend([
        Entry(id="owner-line", text="用户确认：接口保持兼容", src="你改的", section="现在状态"),
        Entry(id="dream-now", text="接口已落地", src="整理", section="现在状态"),
        Entry(id="dream-decision", text="使用既有 API", src="整理", section="定下的决定"),
        Entry(id="dream-open", text="2026-10-20 前完成验收", src="整理", section="没做完"),
        Entry(id="dream-history", text="来自经历", src="整理", section="来龙去脉"),
    ])
    return page


def test_project_page_round_trip_preserves_all_sections(tmp_path: Path) -> None:
    store = LibraryStore(tmp_path, vcs=False)
    store.ensure()
    store.write(_project_page())

    raw = (tmp_path / "事" / "Atlas.md").read_text(encoding="utf-8")
    for heading in ("## 现在状态", "## 定下的决定", "## 没做完", "## 来龙去脉"):
        assert heading in raw

    parsed = store.read("事/Atlas.md")
    assert [entry.section for entry in parsed.current] == [
        "现在状态", "现在状态", "定下的决定", "没做完", "来龙去脉",
    ]
    assert parsed.current[0].src == "你改的"

    # A read→write round trip must not flatten the four sections into 现在/历史.
    store.write(parsed)
    again = (tmp_path / "事" / "Atlas.md").read_text(encoding="utf-8")
    assert again.count("## ") == 4
    assert "## 现在\n" not in again
    assert '"section":"现在状态"' in again


def test_stale_page_write_is_refused_when_the_file_changed(tmp_path: Path) -> None:
    store = LibraryStore(tmp_path, vcs=False)
    store.ensure()
    store.write(_project_page())
    version = store.content_sha("事/Atlas.md")

    page = store.read("事/Atlas.md")
    (tmp_path / "事" / "Atlas.md").write_text(
        (tmp_path / "事" / "Atlas.md").read_text(encoding="utf-8")
        + "- 用户在同一次推理期间手工加的一行\n",
        encoding="utf-8",
    )

    with pytest.raises(MemoryWriteConflict):
        store.write(page, expected_sha256=version)
    assert "用户在同一次推理期间手工加的一行" in (tmp_path / "事" / "Atlas.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_dream_generation_does_not_overwrite_a_concurrent_user_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.memory.library import dream

    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    from atlas.memory.library import MemoryLibrary

    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    now = datetime.now().astimezone()
    library.store.write(Page(
        path=f"经历/{now.date().isoformat()}.md", title="episodes",
        current=[Entry(id="episode-1", text="Atlas 记忆库：完成接口", src="经历",
                       at=now.isoformat(), trigger=["Atlas"])],
    ))
    (tmp_path / ".dream-state.json").write_text(
        json.dumps({"checkpoint": "2000-01-01T00:00:00+00:00"}), encoding="utf-8",
    )

    async def write_project(_library, _model_mgr, name, _entries):
        # The user edits the page while the (simulated) 90s inference runs.
        path = tmp_path / "事" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Atlas\n\n## 现在状态\n- 用户中途写的一行\n", encoding="utf-8")
        return (
            {"现在状态": ["接口已落地"], "定下的决定": ["使用既有 API"],
             "没做完": ["2026-10-20 前完成验收"], "来龙去脉": ["来自经历"]},
            "",
        )

    monkeypatch.setattr(dream, "_write_project", write_project)
    report = await dream.run_dream(library, model_mgr=object())

    assert report["ok"] is False
    assert "changed" in str(report["error"])
    page = (tmp_path / "事" / "Atlas.md").read_text(encoding="utf-8")
    assert "用户中途写的一行" in page
    assert "接口已落地" not in page


# --------------------------------------------------------------------------- queue lease


def test_turn_queue_lease_prevents_a_second_process_from_consuming_the_same_row(tmp_path: Path) -> None:
    queue = TurnQueue(tmp_path)
    row_id = queue.insert(created="2026-11-21T00:00:00+00:00", session="s-1", mode="",
                          user_text="记住我喜欢深色主题", assistant_text="好的")

    first = queue.claim("process-a")
    assert [row["id"] for row in first] == [row_id]
    # The row is leased to process-a, so process-b cannot consume it concurrently.
    assert queue.claim("process-b") == []

    # A failure releases the lease but keeps the retry backoff; resetting the
    # backoff makes the row claimable by whichever process is alive next.
    queue.fail(row_id, "provider unavailable")
    assert queue.claim("process-b") == []
    queue.reset_attempts()
    assert [row["id"] for row in queue.claim("process-b")] == [row_id]