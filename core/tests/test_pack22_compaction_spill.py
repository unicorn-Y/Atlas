"""PACK-22: spill handles, paginated read-back, image offload, zero-gap watermark.

Every case is a unit test (fake clocks/temp dirs, no network or real model).
The smoke test at the end exercises the real filesystem and the real SessionDB:
a >200 KB tool result is spilled and paged back, a multi-turn history with PNG
screenshots is compacted (old images offloaded, current-turn image kept), the
process is discarded, and the handles, image bytes, and archive watermark are
recovered from disk with 100% contiguous coverage.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from pathlib import Path

import pytest

from atlas.compaction import archive as archive_module
from atlas.compaction import pruner, spill_policy
from atlas.compaction.spill_policy import preview_from_handle
from atlas.engine.agent.compaction_image_offload import (
    ImageAttachmentRef,
    attachment_from_placeholder,
    offload_compaction_images,
    resolve_image_attachment,
    resolve_offloaded_image,
)
from atlas.engine.kernel import context as context_module
from atlas.engine.kernel.context import ContextManager
from atlas.spill_store import (
    count_lines,
    load_handle,
    load_handle_by_id,
    read_bytes,
    read_lines,
    save_text,
)

pytestmark = pytest.mark.unit


def _write_counter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count exclusive store writes without disabling the real safety checks."""
    from atlas import spill_store

    calls: list[str] = []
    real = spill_store._write_bytes_exclusive

    def wrapped(path: Path, payload: bytes) -> None:
        real(path, payload)
        calls.append(str(path))

    monkeypatch.setattr(spill_store, "_write_bytes_exclusive", wrapped)
    return calls


def _png(payload_size: int, width: int = 640, height: int = 480) -> bytes:
    """A structurally valid PNG header plus filler, so size probes work."""
    header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", width, height)
    return header + b"\x00" * max(0, payload_size - len(header))


def _data_url(payload: bytes, media: str = "image/png") -> str:
    return f"data:{media};base64," + base64.b64encode(payload).decode("ascii")


# ---------------------------------------------------------------------------
# Spill handles: persist once, page back by line or byte, survive a rebuild


def test_spill_handle_reports_lines_bytes_hash_and_previews(tmp_path: Path) -> None:
    text = "".join(f"line {index:05d} \u6c49\u5b57\n" for index in range(5000))
    saved = save_text(text, directory=tmp_path)
    assert saved is not None
    payload = text.encode("utf-8")
    assert saved["bytes"] == len(payload)
    assert saved["sha256"] == hashlib.sha256(payload).hexdigest()
    assert saved["lines"] == count_lines(payload) == 5000
    assert saved["head_preview"].startswith("line 00000")
    assert saved["tail_preview"].endswith("line 04999 \u6c49\u5b57\n")
    assert saved["hint"] == str(Path(saved["path"]))
    assert saved["locator"] == Path(saved["path"]).as_uri()
    # Legacy save_text shape stays a strict subset of the new mapping.
    assert {"locator", "bytes", "hint"} <= set(saved)
    assert Path(saved["handle_path"]).exists()


def test_spill_pages_match_the_original_by_line_and_byte(tmp_path: Path) -> None:
    lines = [f"row {index:06d} \u6570\u636e" for index in range(8000)]
    text = "\n".join(lines) + "\n"
    payload = text.encode("utf-8")
    saved = save_text(text, directory=tmp_path)
    assert saved is not None
    handle = load_handle(saved["path"])

    page = read_lines(handle, 1234, 5)
    assert page.text.splitlines() == lines[1234:1239]
    assert (page.start_line, page.end_line) == (1234, 1239)
    assert page.page_sha256 == hashlib.sha256(page.text.encode("utf-8")).hexdigest()
    assert not page.eof

    start, length = 70_000, 4096
    byte_page = read_bytes(handle, start, length)
    assert byte_page.byte_start == start
    assert byte_page.byte_end == start + length
    assert byte_page.page_sha256 == hashlib.sha256(payload[start:start + length]).hexdigest()
    assert byte_page.text  # a page may split a multibyte char; the hash is the proof
    aligned = len(lines[0].encode("utf-8")) + 1  # start of line 1
    aligned_page = read_bytes(handle, aligned, 100)
    assert aligned_page.text.startswith(lines[1][:20])

    from atlas.spill_store import read_page

    with pytest.raises(ValueError):
        read_page(handle, line_start=1, byte_start=1)


def test_spill_handle_is_reloadable_after_an_instance_rebuild(tmp_path: Path) -> None:
    text = "reloadable \u4e2d\u6587 output\n" * 300
    saved = save_text(text, directory=tmp_path)
    assert saved is not None
    # Simulate a new process: nothing but the directory and the handle id survive.
    rebuilt = load_handle_by_id(saved["handle_id"], directory=tmp_path)
    assert rebuilt.sha256 == saved["sha256"]
    assert rebuilt.lines == saved["lines"]
    assert read_lines(rebuilt, 10, 3).text == "".join(
        text.splitlines(keepends=True)[10:13]
    )
    assert load_handle(saved["handle_path"]) == rebuilt
    assert load_handle(saved) == rebuilt


def test_spill_writes_each_artifact_once_even_across_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _write_counter(monkeypatch)
    text = "x" * 250_000
    first = save_text(text, directory=tmp_path)
    writes_after_first = len(calls)
    second = save_text(text, directory=tmp_path)
    assert first == second
    # Content file + handle sidecar on the first save; nothing on the second.
    assert writes_after_first == 2
    assert len(calls) == writes_after_first


def test_spill_save_text_keeps_the_legacy_failure_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "\u771f\u5b9e\u6587\u672c" * 100
    assert save_text(text, directory=tmp_path)["bytes"] == len(text.encode("utf-8"))
    monkeypatch.setattr(
        "atlas.engine.tools.spill_safety.ensure_spill_dir",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert save_text(text, directory=tmp_path / "failure") is None


# ---------------------------------------------------------------------------
# Tool-result clip/mask: one write, previews from the handle


def test_clip_persists_once_and_later_mask_reuses_the_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _write_counter(monkeypatch)
    manager = ContextManager({
        "tool_result_limits": {"max_chars": 20_000, "max_tokens": 10_000},
        "microcompact": {"keep_recent_tool_results": 0, "min_token_savings": 1},
    }, output_dir=tmp_path)
    raw = "H" * 30_000 + "T" * 15_000
    clip = manager.clip_tool_result(raw, tool_name="read_file")
    assert clip.output_ref is not None
    assert clip.original_bytes == len(raw.encode("utf-8"))
    assert "[Tool output truncated;" in clip.content
    assert Path(clip.output_ref).read_text(encoding="utf-8") == raw
    writes_after_clip = len(calls)
    assert writes_after_clip == 2  # content + handle sidecar

    history = [
        {"role": "assistant", "tool_calls": [{"id": "c1", "name": "Read"}]},
        {"role": "tool", "tool_call_id": "c1", "name": "Read",
         "content": clip.content, "output_ref": clip.output_ref},
        {"role": "assistant", "tool_calls": [{"id": "c2", "name": "Read"}]},
        {"role": "tool", "tool_call_id": "c2", "name": "Read", "content": "recent"},
    ]
    masked = manager.microcompact(history, budget_tokens=0)
    assert masked[1]["microcompacted"] is True
    assert "Old tool output masked" in masked[1]["content"]
    assert masked[1]["output_ref"] == clip.output_ref
    # The full result was already durable: the mask pass wrote nothing.
    assert len(calls) == writes_after_clip


def test_mask_and_clip_previews_are_utf8_safe_and_bounded(tmp_path: Path) -> None:
    text = "\u6c49" * 400_000  # 1.2 MB, every char outside ASCII
    clipped = spill_policy.spill_clip_tool_output(
        text, directory=tmp_path, max_chars=50_000, max_bytes=400_000,
    )
    assert clipped.output_ref is not None
    assert clipped.clipped_bytes <= 400_000
    assert clipped.clipped_bytes < clipped.original_bytes
    assert "\ufffd" not in clipped.content
    handle = load_handle(clipped.output_ref)
    head, tail = preview_from_handle(handle, head_chars=4096, tail_chars=1024)
    assert len(head) <= 4096 and len(tail) <= 1024
    assert "\ufffd" not in head + tail


def test_pruner_matches_dsh_marker_metrics_and_preserves_rich_blocks() -> None:
    content = "H" * 4096 + "M" * 5000 + "T" * 1024
    history = [
        {"role": "assistant", "tool_calls": [{"id": "call-1", "name": "Read"}]},
        {"role": "tool", "tool_call_id": "call-1", "name": "Read", "content": content},
    ]
    outcome = pruner.prune_history(history, pruner.PruneConfig())
    assert outcome.pruned == 1
    assert outcome.messages[1]["content"].startswith("H" * 4096)
    assert outcome.messages[1]["content"].endswith("T" * 1024)
    assert pruner.PRUNE_MARKER in outcome.messages[1]["content"]
    assert history[1]["content"] == content
    assert pruner.prune_history(outcome.messages, pruner.PruneConfig()).pruned == 0

    blocks = [{"type": "text", "text": "A" * 5000},
              {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}},
              {"type": "text", "text": "B" * 5000}]
    pruned = pruner.prune_content(blocks, pruner.PruneConfig())
    assert isinstance(pruned, list)
    assert [part.get("type") for part in pruned] == ["text", "image_url", "text"]
    assert pruner.content_char_count(pruned) < pruner.content_char_count(blocks)


def test_manual_and_threshold_compaction_share_one_pruner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    views: list[tuple[str, list[dict]]] = []
    real = context_module.prune_history

    def wrapped(history, config=None, **kwargs):
        calls.append("prune")
        return real(history, config, **kwargs)

    monkeypatch.setattr(context_module, "prune_history", wrapped)
    huge = "H" * 4096 + "M" * 5000 + "T" * 1024
    history: list[dict] = [{"role": "system", "content": "system"}]
    for index in range(8):
        history.extend([
            {"role": "user", "content": f"turn {index} " + "u" * 400},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": f"call-{index}", "name": "Read"}]},
            {"role": "tool", "tool_call_id": f"call-{index}", "name": "Read",
             "content": huge if index == 0 else f"result {index}"},
        ])

    async def summarize(old, prompt):
        return "Goal: continue\nOpen items: none"

    async def capture(result):
        views.append((result.method, list(result.messages)))

    import asyncio

    manager = ContextManager()
    manual = asyncio.run(manager.prepare(history, model_window=50_000, summarize=summarize,
                                         manual=True, force=True, before_compact=capture))
    automatic = asyncio.run(manager.prepare(history, model_window=50_000, summarize=summarize,
                                            force=True, before_compact=capture))
    assert calls == ["prune", "prune"]
    assert [method for method, _messages in views] == ["tool_result_prune", "tool_result_prune"]
    assert manual.method == automatic.method == "summary"
    manual_tool = next(message for message in views[0][1]
                       if message.get("tool_call_id") == "call-0")
    automatic_tool = next(message for message in views[1][1]
                          if message.get("tool_call_id") == "call-0")
    assert manual_tool["content"] == automatic_tool["content"]
    assert pruner.PRUNE_MARKER in manual_tool["content"]


# ---------------------------------------------------------------------------
# Zero-gap watermark


def test_boundary_watermark_is_the_newest_held_row_not_the_max_id() -> None:
    held = [
        {"role": "user", "content": "a", "_row_id": 1},
        {"role": "assistant", "content": "b", "_row_id": 2},
        {"role": "user", "content": "c", "_row_id": 3, "_absorbed_row_ids": [4]},
    ]
    watermark = archive_module.archive_watermark(held, lease_watermark=10)
    assert watermark.exact is True
    assert watermark.boundary_watermark == 4
    assert watermark.lease_watermark == 10
    assert watermark.covered_ids == (1, 2, 3, 4)

    active = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    exact_report = archive_module.verify_zero_gap(active, watermark.covered_ids, 4)
    assert exact_report.zero_gap is True
    naive_report = archive_module.verify_zero_gap(active, watermark.covered_ids, 10)
    assert naive_report.zero_gap is False
    assert naive_report.missing == (5, 6, 7, 8, 9, 10)


def test_idless_snapshot_falls_back_to_the_lease_watermark() -> None:
    watermark = archive_module.archive_watermark([{"role": "user", "content": "no ids"}],
                                                 lease_watermark=42)
    assert watermark.exact is False
    assert watermark.boundary_watermark == 42
    assert watermark.covered_ids == ()


def test_watermark_reports_zero_for_an_already_archived_newest_row() -> None:
    class FakeDb:
        def get_message_role(self, session_id: str, row_id: int) -> str | None:
            return None

    watermark = archive_module.archive_watermark(
        [{"role": "user", "content": "a", "_row_id": 9}],
        lease_watermark=12, session_db=FakeDb(), session_id="s",
    )
    assert watermark.boundary_watermark == 12
    assert watermark.exact is False


# ---------------------------------------------------------------------------
# Image offload


def test_image_offload_keeps_the_current_turn_and_resolves_after_rebuild(tmp_path: Path) -> None:
    store = tmp_path / "images"
    old_payload = _png(90_000, 800, 600)
    current_payload = _png(80_000, 1024, 768)
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "old screenshot"},
            {"type": "image_url", "image_url": {"url": _data_url(old_payload)}},
        ]},
        {"role": "assistant", "content": "working"},
        # The current turn: its user screenshot is older than the last two
        # messages because the turn produced many tool results afterward.
        {"role": "user", "content": [
            {"type": "text", "text": "latest screenshot"},
            {"type": "image_url", "image_url": {"url": _data_url(current_payload)}},
        ]},
        {"role": "assistant", "content": "reading"},
        {"role": "tool", "tool_call_id": "t1", "content": "r1"},
        {"role": "tool", "tool_call_id": "t2", "content": "r2"},
        {"role": "tool", "tool_call_id": "t3", "content": "r3"},
        {"role": "tool", "tool_call_id": "t4", "content": "r4"},
    ]
    output, stats = offload_compaction_images(
        messages, store_dir=store, keep_recent_messages=2, keep_recent_turns=1,
    )
    assert stats["offloaded_images"] == 1
    assert output[0]["content"][1]["type"] == "text"
    placeholder = output[0]["content"][1]
    assert "已卸载的图片" in placeholder["text"]
    reference = ImageAttachmentRef.from_dict(placeholder["attachment"])
    assert reference is not None and reference.media_type == "image/png"
    assert (reference.width, reference.height) == (800, 600)
    # Current turn image stays inline even though it is > keep_recent_messages back.
    assert output[2]["content"][1]["type"] == "image_url"
    assert output[2]["content"][1]["image_url"]["url"] == _data_url(current_payload)
    assert output[0] is not messages[0]

    # Rebuild: a fresh call with no in-memory state reads the bytes + media type back.
    payload, media = resolve_image_attachment(placeholder)
    assert payload == old_payload and media == "image/png"
    legacy_payload, legacy_media = resolve_offloaded_image(placeholder["text"])
    assert legacy_payload == old_payload and legacy_media == "image/png"
    from_path_payload, from_path_media = resolve_offloaded_image(reference.path)
    assert from_path_payload == old_payload and from_path_media == "image/png"
    assert attachment_from_placeholder(placeholder["text"]).sha256 == reference.sha256

    # A second pass is idempotent: the placeholder is reused, never rewritten.
    again, again_stats = offload_compaction_images(
        output, store_dir=store, keep_recent_messages=2, keep_recent_turns=1,
    )
    assert again_stats["offloaded_images"] == 0
    assert again_stats["reused_attachments"] == 1
    assert again[0] is output[0]


def test_image_offload_accepts_anthropic_base64_blocks(tmp_path: Path) -> None:
    payload = b"y" * 70_000
    messages = [
        {"role": "user", "content": [{
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.b64encode(payload).decode("ascii")},
        }]},
        {"role": "user", "content": "recent"},
    ]
    output, stats = offload_compaction_images(
        messages, store_dir=tmp_path / "images", keep_recent_messages=1,
    )
    assert stats["offloaded_images"] == 1
    assert output[0]["content"][0]["type"] == "text"
    assert output[0]["content"][0]["attachment"]["media_type"] == "image/jpeg"


# ---------------------------------------------------------------------------
# Real smoke: >200 KB spill, multi-turn screenshots, destroyed instance, rebuild


def test_real_smoke_spill_images_and_zero_gap_archive_survive_rebuild(tmp_path: Path) -> None:
    from atlas.engine.session_sync import (
        begin_session_compaction,
        compact_session_messages,
        read_session_model_messages,
        restore_session_snapshot,
    )
    from atlas.engine.state.atlas_state import SessionDB

    spill_dir = tmp_path / "spill"
    image_dir = tmp_path / "images"
    text = "".join(f"{index:06d} \u6d4b\u8bd5\u884c payload-{index}\n" for index in range(12_000))
    payload = text.encode("utf-8")
    assert len(payload) > 200_000

    # ---- 1. spill the >200 KB output once and page it back -------------------
    manager = ContextManager(
        {"tool_result_limits": {"max_chars": 30_000, "max_tokens": 20_000}},
        output_dir=spill_dir,
    )
    clip = manager.clip_tool_result(text, tool_name="local_shell")
    assert clip.output_ref is not None
    saved = load_handle(clip.output_ref)
    assert saved.bytes == len(payload)
    assert saved.sha256 == hashlib.sha256(payload).hexdigest()
    lines = text.splitlines()
    page = read_lines(saved, 6000, 25)
    assert page.text.splitlines() == lines[6000:6025]
    byte_page = read_bytes(saved, 123_456, 8192)
    assert byte_page.page_sha256 == hashlib.sha256(payload[123_456:123_456 + 8192]).hexdigest()
    assert Path(clip.output_ref).read_text(encoding="utf-8") == text

    # ---- 2. multi-turn screenshots: old offloaded, current tail kept ---------
    png_a = _png(90_000, 800, 600)
    png_b = _png(70_000, 300, 200)
    history = [
        {"role": "user", "content": [
            {"type": "text", "text": "first screenshot"},
            {"type": "image_url", "image_url": {"url": _data_url(png_a)}},
        ]},
        {"role": "assistant", "content": "loaded"},
        {"role": "user", "content": [
            {"type": "text", "text": "second screenshot"},
            {"type": "image_url", "image_url": {"url": _data_url(png_b)}},
        ]},
        {"role": "assistant", "content": "tool calling"},
    ]
    history.extend({"role": "tool", "tool_call_id": f"t{index}", "content": "x" * 3000}
                   for index in range(8))
    offloaded, stats = offload_compaction_images(
        history, store_dir=image_dir, keep_recent_messages=4, keep_recent_turns=1,
    )
    assert stats["offloaded_images"] == 1  # only the first turn's image
    first_placeholder = offloaded[0]["content"][1]
    assert "已卸载的图片" in first_placeholder["text"]
    assert offloaded[2]["content"][1]["type"] == "image_url"  # current turn kept

    # prepare() integrates the same offload: the pre-summary view carries the
    # placeholder for the old image and the inline current-turn image.
    captured = []

    async def summarize(old, prompt):
        return "Goal: finish the smoke test\nOpen items: verify rebuild"

    async def capture(result):
        captured.append(result)

    import asyncio

    context = ContextManager({}, output_dir=spill_dir)
    asyncio.run(context.prepare(
        history, model_window=50_000, summarize=summarize,
        manual=True, force=True, before_compact=capture,
    ))
    assert captured and isinstance(captured[0].messages, list)
    prepared = captured[0].messages
    assert any(
        isinstance(part, dict) and "已卸载的图片" in str(part.get("text"))
        for message in prepared if isinstance(message.get("content"), list)
        for part in message["content"]
    )
    assert any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for message in prepared if isinstance(message.get("content"), list)
        for part in message["content"]
    )

    # ---- 3. archive with the exact held-row watermark, then rebuild ----------
    home = tmp_path / "engine"
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("smoke", "api_server")
        for index in range(10):
            db.append_message("smoke", "user", content=f"row {index + 1}")
        full = read_session_model_messages(home, "smoke")
        assert [message["_row_id"] for message in full] == list(range(1, 11))
        held = full[:7]  # snapshot taken before rows 8-10 arrived
        boundary = archive_module.archive_watermark(held, lease_watermark=10)
        assert boundary.boundary_watermark == 7 and boundary.exact is True
        holder = "smoke-compaction"
        lease_watermark = begin_session_compaction(home, "smoke", holder)
        assert lease_watermark == 10  # max active id, not the held boundary
        compacted = [{
            "role": "user",
            "content": "[Conversation continuation summary]\nGoal: smoke archive",
            "_compressed_summary": True,
        }]
        compact_session_messages(
            home, "smoke", holder, boundary.boundary_watermark, held, compacted,
            snapshot_state={"plan": None, "todo": None, "open_tool_call_ids": [],
                            "turn_context_projection": [], "turn_context_ref_index": []},
        )
        active_before = list(range(1, 11))

    # New process/instance: nothing but the files remain.
    snapshot = restore_session_snapshot(home, "smoke")
    assert snapshot is not None and snapshot["legacy"] is False
    assert snapshot["snapshot"]["boundary_watermark"] == 7
    assert snapshot["post_snapshot_count"] == 3  # rows 8-10 cloned verbatim
    contents = [message.get("content") for message in snapshot["messages"]]
    assert "row 8" in contents and "row 9" in contents and "row 10" in contents

    with SessionDB(db_path=home / "state.db") as db:
        assert all(row_id > 7 for row_id in db.get_active_message_ids("smoke"))
    report = archive_module.verify_zero_gap(active_before, boundary.covered_ids, 7)
    assert report.zero_gap is True and report.missing == () and report.beyond == ()

    # ---- 4. disk handles and image bytes are recovered after the rebuild ----
    reloaded = load_handle_by_id(saved.handle_id, directory=spill_dir)
    assert reloaded.sha256 == saved.sha256
    assert read_lines(reloaded, 6000, 25).text.splitlines() == lines[6000:6025]
    image_bytes, media = resolve_image_attachment(first_placeholder)
    assert image_bytes == png_a and media == "image/png"
    sidecar = Path(first_placeholder["attachment"]["path"]).with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8"))["sha256"] == hashlib.sha256(png_a).hexdigest()
