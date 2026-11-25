"""HPACK-60 deferred-diagnostic tests: supersede, bounded settle, once-only delivery, TS path."""

from __future__ import annotations

import threading
import time

import pytest

from atlas.lsp import deferred_diagnostics as dd


@pytest.mark.unit
def test_newer_edit_supersedes_older_verdict_for_same_file():
    queue = dd.DeferredDiagnostics(clock=lambda: 100.0)
    first = queue.enqueue("sess-1", "/work/a.py", "first verdict")
    second = queue.enqueue("sess-1", "/work/a.py", "second verdict")
    assert first is not None and second is not None
    assert first.seq < second.seq
    assert second.superseded == 1
    assert [verdict.text for verdict in queue.pending("sess-1")] == ["second verdict"]
    other = queue.enqueue("sess-1", "/work/b.py", "other file")
    assert other is not None
    assert [verdict.path for verdict in queue.pending("sess-1")] == ["/work/a.py", "/work/b.py"]
    assert queue.superseded_count == 1

    # 忙时入队：两个线程抢同一文件，最终只留一条（seq 更大的那条）。
    concurrent = dd.DeferredDiagnostics()
    barrier = threading.Barrier(2)

    def writer(text: str) -> None:
        barrier.wait(5.0)
        for _ in range(10):
            concurrent.enqueue("sess", "/work/c.py", text)

    threads = [threading.Thread(target=writer, args=(text,)) for text in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)
    pending = concurrent.pending("sess")
    assert len(pending) == 1
    assert concurrent.superseded_count == 19


@pytest.mark.unit
def test_delivery_is_consumed_once_and_callback_fires_once():
    delivered_calls: list[tuple[str, tuple]] = []
    queue = dd.DeferredDiagnostics(
        on_deliver=lambda session, items: delivered_calls.append((session, items)),
    )
    queue.enqueue("sess-1", "/work/a.py", "verdict A")
    queue.enqueue("sess-1", "/work/b.py", "verdict B")
    queue.enqueue("sess-2", "/work/c.py", "other session")

    first = queue.deliver_for_tool_result("sess-1")
    assert [verdict.text for verdict in first] == ["verdict A", "verdict B"]
    assert queue.pending("sess-1") == ()
    assert queue.deliver_for_tool_result("sess-1") == ()
    assert queue.deliver_for_user_turn("sess-1") == ()
    assert queue.pending("sess-2") != ()
    assert len(delivered_calls) == 1
    assert delivered_calls[0][0] == "sess-1"
    assert dd.render_block(first).startswith("写后延迟诊断（2 个文件）")
    assert dd.render_block(()) == ""


@pytest.mark.unit
def test_fast_path_selection_for_typescript_style_files():
    queue = dd.DeferredDiagnostics()
    assert queue.is_fast_path("/work/app.ts") and queue.is_fast_path("/work/view.tsx")
    assert queue.is_fast_path("/work/legacy.js") and queue.is_fast_path("/work/mod.mjs")
    assert not queue.is_fast_path("/work/app.py")
    assert queue.plan_delivery("/work/app.ts", 0.02) == "inline"
    assert queue.plan_delivery("/work/app.ts", 0.50) == "deferred"
    assert queue.plan_delivery("/work/app.py", 0.02) == "deferred"
    assert queue.plan_delivery("/work/app.ts") == "deferred"  # 未测耗时：不冒丢裁决的险
    # 快路径内完成的裁决不入队；超预算的入队。
    assert queue.enqueue("sess", "/work/app.ts", "fast", elapsed=0.01) is None
    assert queue.pending("sess") == ()
    queued = queue.enqueue("sess", "/work/app.ts", "slow", elapsed=0.5)
    assert queued is not None and queued.fast_path is True


@pytest.mark.unit
def test_settle_for_agent_is_bounded_and_reports_still_pending():
    queue = dd.DeferredDiagnostics()
    token = queue.track_check("sess-1", "/work/a.py")
    queue.enqueue("sess-1", "/work/a.py", "diagnostics text")

    started = time.monotonic()
    result = queue.settle_for_agent("sess-1", timeout=0.2)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0  # 有界：绝不无限等待
    assert [verdict.text for verdict in result.delivered] == ["diagnostics text"]
    assert result.still_pending == ("/work/a.py",)
    assert result.timed_out is True and result.complete is False
    assert 0.15 <= result.waited_seconds < 2.0

    queue.settle_check(token)
    queue.enqueue("sess-1", "/work/a.py", "second verdict")
    second = queue.settle_for_agent("sess-1", timeout=5.0)
    assert [verdict.text for verdict in second.delivered] == ["second verdict"]
    assert second.still_pending == ()
    assert second.complete is True and second.timed_out is False

    # 负超时按 0 处理：仍是有界调用。
    assert queue.settle_for_agent("sess-1", timeout=-5.0).delivered == ()


@pytest.mark.unit
def test_settle_releases_as_soon_as_a_real_thread_check_settles():
    queue = dd.DeferredDiagnostics()
    token = queue.track_check("sess-1", "/work/x.py")
    queue.enqueue("sess-1", "/work/x.py", "text")
    release = threading.Event()

    def checker() -> None:
        release.wait(5.0)
        queue.settle_check(token)

    results: list[dd.SettleResult] = []

    def settler() -> None:
        results.append(queue.settle_for_agent("sess-1", timeout=5.0))

    checker_thread = threading.Thread(target=checker, daemon=True)
    settler_thread = threading.Thread(target=settler, daemon=True)
    checker_thread.start()
    settler_thread.start()
    started = time.monotonic()
    release.set()
    settler_thread.join(timeout=5.0)
    checker_thread.join(timeout=5.0)
    assert results and results[0].delivered[0].text == "text"
    assert results[0].still_pending == () and results[0].complete
    assert time.monotonic() - started < 3.0


@pytest.mark.unit
async def test_async_settle_waits_bounded_then_delivers():
    queue = dd.DeferredDiagnostics()
    token = queue.track_check("sess-1", "/work/a.py")
    queue.enqueue("sess-1", "/work/a.py", "async text")
    pending = await queue.settle_for_agent_async("sess-1", timeout=0.2)
    assert pending.delivered and pending.still_pending == ("/work/a.py",)

    queue.settle_check(token)
    queue.enqueue("sess-1", "/work/a.py", "ready text")
    settled = await queue.settle_for_agent_async("sess-1", timeout=2.0)
    assert [verdict.text for verdict in settled.delivered] == ["ready text"]
    assert settled.complete


@pytest.mark.unit
def test_enqueue_verdict_formats_diagnostics_and_ignores_clean_verdicts():
    queue = dd.DeferredDiagnostics()
    diagnostic = {
        "range": {"start": {"line": 4, "character": 0}, "end": {"line": 4, "character": 3}},
        "message": "x is not defined", "severity": 1, "source": "typescript",
    }
    verdict = queue.enqueue_verdict("sess", "/work/a.py", [diagnostic], server_id="typescript")
    assert verdict is not None
    assert "LSP 延迟诊断 · typescript · /work/a.py" in verdict.text
    assert "第 5 行 error: x is not defined [typescript]" in verdict.text
    assert queue.enqueue_verdict("sess", "/work/a.py", []) is None
    assert queue.clear("sess") == 1
    assert queue.pending("sess") == ()
