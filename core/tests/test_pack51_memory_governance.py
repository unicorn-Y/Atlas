"""PACK-51: memory library index, lifecycle, forget purge and dream governance.

These tests lock the invariants that the earlier audit thought were missing:
the index lifecycle can be stopped (bounded embedding join + WAL checkpoint),
forget cleans derived state even when sync() is skipped, dream conflicts are
per-project, and every /context renderer path is NameError-proof.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from atlas.memory.library import MemoryLibrary, extract
from atlas.memory.library import dream as dream_mod
from atlas.memory.library.store import ME, SRC_SAID, Entry, MemoryWriteConflict, Page

pytestmark = pytest.mark.unit

SECRET = "极光密钥城市杭州"


def fake_embed(texts):
    vectors = []
    for text in texts:
        value = float(sum(ord(char) for char in text) % 97) + 1.0
        vectors.append([value, 1.0, 0.5])
    return vectors


def add_fact(library: MemoryLibrary, key: str, value: str, text: str) -> str:
    library.ready()
    library._apply(
        [extract.Proposal(op="set", key=key, value=value, text=text, quote=text)],
        text, "s1", "", datetime.now().astimezone(),
    )
    return library.store.read(ME).current[-1].id


# --------------------------------------------------------------------------- #
# 1. Lifecycle: start/stop services, embedding worker, sqlite checkpoint
# --------------------------------------------------------------------------- #
def test_memory_services_start_stop_are_idempotent_and_restartable(tmp_path, monkeypatch):
    from atlas.api import memory_library_router as router
    from atlas.memory.library import embed as embed_module

    monkeypatch.setattr(embed_module, "embed_texts", fake_embed)
    monkeypatch.delenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", raising=False)
    library = MemoryLibrary(tmp_path, vcs=False)
    monkeypatch.setattr(router, "get_library", lambda: library)
    monkeypatch.setattr(router, "_dream_task", None)
    monkeypatch.setattr(router, "_services_started", False)

    async def scenario() -> None:
        await router.start_memory_services()
        first_task = router._dream_task
        assert first_task is not None and not first_task.done()
        await router.start_memory_services()  # idempotent: same task, no duplicate
        assert router._dream_task is first_task
        assert library.index._closed is False

        await router.stop_memory_services()
        assert router._dream_task is None
        assert library.index._closed is True
        assert library.index._db is None
        assert library.index.embedding_state == "stopped"

        await router.stop_memory_services()  # idempotent teardown
        assert router._dream_task is None

        # The compatibility aliases are the same lifecycle (thin delegation).
        await router.start_dream_scheduler()
        assert router._dream_task is not None
        assert library.index._closed is False
        library.ready()
        assert library.index.search("任意") is not None  # usable after resume
        await router.stop_dream_scheduler()
        assert router._dream_task is None
        assert library.index._closed is True

    asyncio.run(scenario())


def test_start_memory_services_survives_partial_init_and_stop_still_cleans(tmp_path, monkeypatch):
    from atlas.api import memory_library_router as router

    library = MemoryLibrary(tmp_path, vcs=False)
    monkeypatch.setattr(router, "get_library", lambda: library)
    monkeypatch.setattr(router, "_dream_task", None)
    monkeypatch.setattr(router, "_services_started", False)

    def broken_start(self):
        raise OSError("memory root is not writable yet")

    monkeypatch.setattr(type(library), "start_services", broken_start)

    async def scenario() -> None:
        await router.start_memory_services()  # must not abort application boot
        assert router._dream_task is not None
        await router.stop_memory_services()
        assert router._dream_task is None
        assert router._services_started is False

    asyncio.run(scenario())


def test_stop_services_bounded_join_and_no_stale_vector_write(tmp_path, monkeypatch):
    from atlas.memory.library import embed as embed_module

    release = threading.Event()
    entered = threading.Event()

    def blocking_embed(texts):
        entered.set()
        assert release.wait(4.0)
        return fake_embed(texts)

    library = MemoryLibrary(tmp_path, vcs=False)
    monkeypatch.setattr(embed_module, "embed_texts", blocking_embed)
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    library.ready()
    library.add_entry(ME, "等待向量化的一条记忆", session="s", ref="s@1")
    monkeypatch.delenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", raising=False)

    library.index.schedule_embeddings()
    assert entered.wait(4.0), "embedding worker never started"

    result = asyncio.run(library.stop_services(timeout=0.2))
    assert result["closed"] is True
    assert result["thread_joined"] is False, "blocked worker must not hang shutdown"
    assert result["checkpoint"]["performed"] is True
    assert library.index._closed is True and library.index._db is None

    raw = library.index._embedding_thread
    assert raw is not None
    release.set()
    raw.join(3.0)
    assert not raw.is_alive(), "worker must exit after the stop event"

    library.index.resume()
    with library.index._lock:
        assert library.index._conn().execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == 0


def test_forget_does_not_leave_fts_vectors_caches_or_queue_copy(tmp_path, monkeypatch):
    from atlas.memory.library import embed as embed_module

    monkeypatch.setattr(embed_module, "embed_texts", fake_embed)
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    forgotten = library.add_entry(ME, SECRET)
    leftover = library.add_entry(ME, "一条无关的普通记忆")
    library.queue.insert(created=datetime.now().astimezone().isoformat(timespec="seconds"),
                         session="s1", mode="", user_text=f"我提过 {SECRET}", assistant_text="好的",
                         workspace="")
    unrelated_row = library.queue.insert(
        created=datetime.now().astimezone().isoformat(timespec="seconds"),
        session="s2", mode="", user_text="另一件无关的事", assistant_text="好", workspace="")

    assert library.index.embed_missing() >= 1
    query = SECRET
    library.index._vector_search(query, kinds=("fact", "dream"), include_history=True,
                                 now=datetime.now().astimezone(), exclude_paths=())
    assert library.index._vector_cache, "vector cache must be primed before forget"
    library.index.entities()
    assert library.index._entities_cache is not None

    # Prove forget no longer relies on sync(): skip it entirely.
    original_sync = library.index.sync
    monkeypatch.setattr(library.index, "sync", lambda: 0)
    report = library.forget_entry(forgotten["id"])
    monkeypatch.setattr(library.index, "sync", original_sync)

    assert report["queue_rows"] == 1
    with library.index._lock:
        db = library.index._conn()
        assert db.execute("SELECT COUNT(*) FROM items WHERE id = ?",
                          (forgotten["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM vectors WHERE id = ?",
                          (forgotten["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM items_fts WHERE body LIKE ?",
                          (f"%{SECRET}%",)).fetchone()[0] == 0
    assert library.index._idf_cache is None
    assert library.index._vector_cache == {}
    assert library.index._vector_matrix_cache is None
    assert library.index._entities_cache is None
    assert SECRET not in (tmp_path / ME).read_text(encoding="utf-8")
    assert leftover["id"] in {e.id for e in library.store.read(ME).current}

    # Pending queue: matching rows blanked in place, unrelated rows untouched.
    queue_rows = {row["id"]: row for row in library.queue.pending()}
    assert SECRET not in str(queue_rows[1]["user_text"])
    assert queue_rows[unrelated_row]["user_text"] == "另一件无关的事"

    # Restart + rebuild: the phrase must not come back from any derived store.
    library.index.rebuild()
    restarted = MemoryLibrary(tmp_path, vcs=False)
    restarted.ready()
    assert restarted.search(SECRET, include_history=True) == []
    with restarted.index._lock:
        db = restarted.index._conn()
        assert db.execute("SELECT COUNT(*) FROM vectors v JOIN items i ON i.id=v.id "
                          "WHERE i.text LIKE ?", (f"%{SECRET}%",)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM items_fts WHERE body LIKE ?",
                          (f"%{SECRET}%",)).fetchone()[0] == 0


def test_forget_of_an_extracted_entry_purges_the_index(tmp_path, monkeypatch):
    from atlas.memory.library import embed as embed_module

    monkeypatch.setattr(embed_module, "embed_texts", fake_embed)
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    now = datetime.now().astimezone()
    entry_id = add_fact(library, "user.secret.city", SECRET, f"住在{SECRET}")
    assert library.index.embed_missing() >= 1
    assert library.index.search(SECRET)

    result = library._apply(
        [extract.Proposal(op="forget", key="user.secret.city", value=SECRET,
                          text=f"住在{SECRET}", quote=SECRET)],
        SECRET, "s1", "", now,
    )
    assert result.forgotten == [entry_id]
    assert result.forgotten_paths == [ME]
    library.index.sync()
    assert library.index.search(SECRET, include_history=True) == []
    with library.index._lock:
        assert library.index._conn().execute(
            "SELECT COUNT(*) FROM vectors WHERE id = ?", (entry_id,)).fetchone()[0] == 0
        assert library.index._conn().execute(
            "SELECT COUNT(*) FROM items_fts WHERE body LIKE ?", (f"%{SECRET}%",)).fetchone()[0] == 0


# --------------------------------------------------------------------------- #
# 2. Concurrency: sync/embed/search racing a forget, integrity stays intact
# --------------------------------------------------------------------------- #
def test_concurrent_sync_embed_search_and_forget_keep_index_consistent(tmp_path, monkeypatch):
    from atlas.memory.library import embed as embed_module

    monkeypatch.setattr(embed_module, "embed_texts", fake_embed)
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    forgotten = library.add_entry(ME, SECRET)
    for i in range(3):
        library.add_entry(ME, f"并发写作的普通记忆第{i}条")
    now = datetime.now().astimezone()
    churn = Page(path="事/并发.md", title="并发")
    churn.current.append(Entry(id="churn-1", text="初始并发内容", at=now.isoformat()))
    library.store.write(churn)
    library.index.sync()
    library.index.embed_missing()

    errors: list[BaseException] = []
    stop = threading.Event()

    def writer() -> None:
        try:
            for i in range(20):
                page = library.store.read("事/并发.md")
                page.current[:] = [Entry(id="churn-1", text=f"第{i}轮并发内容",
                                         at=now.isoformat())]
                library.store.write(page)
                library.index.sync()
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)

    def searcher() -> None:
        try:
            while not stop.is_set():
                library.index.search("并发")
                library.index.search(SECRET)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def embedder() -> None:
        try:
            for _ in range(5):
                library.index.embed_missing()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def forgetter() -> None:
        try:
            library.forget_entry(forgotten["id"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=searcher),
               threading.Thread(target=embedder), threading.Thread(target=forgetter)]
    for thread in threads:
        thread.start()
    # The searcher runs until every finite worker is done; join those first so
    # the loop does not spin for the whole test timeout.
    for thread in (threads[0], threads[2], threads[3]):
        thread.join(30)
    stop.set()
    for thread in threads:
        thread.join(30)
    assert errors == []

    library.index.sync()
    library.index.embed_missing()
    hits = library.index.search(SECRET, include_history=True)
    assert hits == []
    with library.index._lock:
        db = library.index._conn()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM vectors WHERE id = ?",
                          (forgotten["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM items_fts WHERE body LIKE ?",
                          (f"%{SECRET}%",)).fetchone()[0] == 0
        items = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        fts = db.execute("SELECT COUNT(*) FROM items_fts").fetchone()[0]
        assert items == fts, "every item keeps exactly one FTS row"


# --------------------------------------------------------------------------- #
# 3. Dream: per-project conflict skip, no user-edit overwrite, checkpoint held
# --------------------------------------------------------------------------- #
async def _dream_with_conflict(library: MemoryLibrary, user_edit: bool):
    now = datetime.now().astimezone()
    page = Page(path=f"经历/{now.date().isoformat()}.md", title="episodes")
    page.current.extend([
        Entry(id="e-alpha", text="Alpha 项目：完成接口", src="经历", at=now.isoformat(),
              trigger=["Alpha"]),
        Entry(id="e-beta", text="Beta 项目：完成前端", src="经历", at=now.isoformat(),
              trigger=["Beta"]),
    ])
    library.store.write(page)
    state = library.store.root / ".dream-state.json"
    state.write_text(json.dumps({"checkpoint": "2000-01-01T00:00:00+00:00"}), encoding="utf-8")

    async def write_project(_library, _model_mgr, name, _entries):
        existing = _library.store.read(f"事/{name}.md").render()
        if name == "Alpha" and user_edit:
            # run_dream captured the version before inference; model that with the
            # page as the model saw it (empty), then let the user save.
            existing = ""
            edited = _library.store.read("事/Alpha.md")
            edited.current = [Entry(text="用户手写的 Alpha 决定", src=SRC_SAID,
                                    at=now.isoformat())]
            _library.store.write(edited)
        return (
            {"现在状态": [f"模型写的 {name} 现状"], "定下的决定": [f"模型定的 {name} 决定"],
             "没做完": [], "来龙去脉": [f"{name} 来龙去脉"]},
            existing,
        )

    original = dream_mod._write_project
    dream_mod._write_project = write_project
    try:
        return await dream_mod.run_dream(library, model_mgr=object())
    finally:
        dream_mod._write_project = original


def test_dream_conflict_skips_one_project_and_holds_checkpoint(tmp_path):
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    report = asyncio.run(_dream_with_conflict(library, user_edit=True))

    assert report["ok"] is True
    assert [item["project"] for item in report["skipped"]] == ["Alpha"]
    assert report["projects"] == ["Beta"]
    assert report["checkpoint_advanced"] is False
    assert json.loads((tmp_path / ".dream-state.json").read_text(encoding="utf-8"))[
        "checkpoint"] == "2000-01-01T00:00:00+00:00"
    alpha = library.store.read("事/Alpha.md")
    assert [entry.text for entry in alpha.current] == ["用户手写的 Alpha 决定"]
    assert "模型写的 Alpha 现状" not in (tmp_path / "事" / "Alpha.md").read_text(encoding="utf-8")
    assert "模型写的 Beta 现状" in (tmp_path / "事" / "Beta.md").read_text(encoding="utf-8")


def test_dream_retry_after_conflict_preserves_the_user_edit_and_advances(tmp_path):
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    first = asyncio.run(_dream_with_conflict(library, user_edit=True))
    assert first["checkpoint_advanced"] is False

    second = asyncio.run(_dream_with_conflict(library, user_edit=False))
    assert second["ok"] is True and second["checkpoint_advanced"] is True
    assert set(second["projects"]) == {"Alpha", "Beta"}
    alpha = library.store.read("事/Alpha.md")
    texts = [entry.text for entry in alpha.current]
    assert "用户手写的 Alpha 决定" in texts
    assert "模型写的 Alpha 现状" in texts
    checkpoint = json.loads((tmp_path / ".dream-state.json").read_text(encoding="utf-8"))[
        "checkpoint"]
    assert checkpoint > "2000"


def test_store_cas_rejects_a_page_changed_after_read(tmp_path):
    library = MemoryLibrary(tmp_path, vcs=False)
    library.ready()
    version = library.store.content_sha(ME)
    page = library.store.read(ME)
    page.current.append(Entry(text="新写的一行", src=SRC_SAID))
    edited = library.store.read(ME)
    edited.current.append(Entry(text="用户插入的一行", src=SRC_SAID))
    library.store.write(edited)
    with pytest.raises(MemoryWriteConflict):
        library.store.write(page, expected_sha256=version)
    assert "用户插入的一行" in (tmp_path / ME).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 4. /context renderers: every path + hostile payloads, no NameError
# --------------------------------------------------------------------------- #
def test_context_renderers_cover_sources_empty_and_unknown_categories(monkeypatch):
    from atlas.engine.agent import context_breakdown as cb

    monkeypatch.setenv("ATLAS_LANG", "zh")
    base = {
        "categories": [{"color": "var(--x)", "id": "conversation",
                        "label": "Conversation", "tokens": 120}],
        "context_max": 1000, "context_percent": 12, "context_used": 120,
        "context_source": "provider_usage_plus_estimate",
        "context_estimated": True, "estimated_total": 120,
    }
    lines = cb.render_context_breakdown_lines(base, details={"skills": [], "toolsets": []})
    assert any("提供方用量 + 估算" in line for line in lines)
    assert any("120" in line for line in lines)

    # Empty payload / empty categories have a stable "no data" answer and a
    # full 100-cell grid (no free-space-only crash).
    empty = cb.render_context_breakdown_lines({})
    assert any(cb.t("gateway.context.no_data_yet") in line for line in empty)
    assert len(cb.render_context_grid({})) == cb._GRID_ROWS
    assert len(cb.render_context_category_lines({})) >= 2

    # Unknown source is shown verbatim; unknown category id gets the fallback
    # glyph instead of a missing-key crash.
    unknown = dict(base, context_source="mystery_source")
    unknown["categories"] = [{"id": "unknown_cat", "label": "Unknown", "tokens": 55}]
    rendered = cb.render_context_breakdown_lines(unknown, details=None)
    assert any("mystery_source" in line for line in rendered)
    assert any("▪" in line for line in rendered)

    # A malformed payload (non-mapping rows, junk numbers) is ignored, not fatal.
    hostile = {"categories": ["oops", None, {"id": "conversation", "tokens": "NaN"}],
               "context_max": "bad", "context_used": None, "context_percent": "x",
               "context_source": {"unhashable": True}, "estimated_total": "?"}
    rendered = cb.render_context_breakdown_lines(
        hostile, details={"skills": "nope", "toolsets": [None]})
    assert rendered and isinstance(rendered, list)


def test_context_details_cap_and_malformed_rows(monkeypatch):
    from atlas.engine.agent import context_breakdown as cb

    monkeypatch.setenv("ATLAS_LANG", "en")
    toolsets = [{"toolset": f"group{i}", "tool_count": i, "schema_tokens": i * 10}
                for i in range(cb._DETAILS_TABLE_LIMIT + 3)]
    lines = cb.render_context_details_lines({"toolsets": toolsets, "skills": [
        {"name": "skill", "index_tokens": 5, "skill_md_tokens": None},
        {"name": "broken"},  # missing numbers must not raise
    ]})
    assert sum(1 for line in lines if line.startswith("group")) == cb._DETAILS_TABLE_LIMIT
    assert any("more" in line for line in lines)
    assert any("skill" in line for line in lines)


def test_compute_session_context_breakdown_reports_provider_usage_and_details(monkeypatch):
    from atlas.engine.agent import context_breakdown as cb

    monkeypatch.setenv("ATLAS_LANG", "en")

    class Compressor:
        context_length = 1000
        last_prompt_tokens = 400
        last_real_prompt_tokens = 400

    agent = SimpleNamespace(
        system_prompt="<available_skills>skill-a</available_skills> base prompt",
        tools=[{"type": "function", "function": {"name": "read_file"}},
               {"type": "function", "function": {"name": "mcp_search"}}],
        context_compressor=Compressor(),
        model="test-model",
        _memory_store=None,
    )
    payload = cb.compute_session_context_breakdown(agent, [{"role": "user", "content": "hi"}])
    assert payload["context_source"] == "provider_usage"
    assert payload["context_estimated"] is False
    assert payload["context_used"] == 400
    assert {cat["id"] for cat in payload["categories"]} >= {"conversation", "tool_definitions"}
    details = cb.compute_context_details(agent)
    assert details["toolsets"]
    rendered = cb.render_context_breakdown_lines(payload, details=details)
    assert any("provider usage" in line for line in rendered)


def test_queue_sqlite_uses_wal_and_busy_timeout(tmp_path):
    from atlas.memory.library.queue import TurnQueue

    queue = TurnQueue(tmp_path)
    queue.insert(created="2026-01-01T00:00:00+00:00", session="s", mode="",
                 user_text="hi", assistant_text="")
    with queue._connection() as db:
        assert str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(db.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000
