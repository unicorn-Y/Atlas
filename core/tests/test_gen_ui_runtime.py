# ruff: noqa: E501
"""Unit tests for the Gen UI runtime: projection, sandbox documents and state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.genui import (
    GEN_UI_STATE_MAX_BYTES,
    GenUiError,
    GenUiPathError,
    GenUiRuntime,
    GenUiStateStore,
    build_export_document,
    build_sandbox_document,
    collect_gen_ui_references,
    project_gen_ui_references,
    resolve_gen_ui_document,
    strip_gen_ui_references,
    validate_reference_payload,
)

pytestmark = pytest.mark.unit

FRAGMENT = '<div id="chart"><p>Hello</p><script>window.done = true;</script></div>'


def _write_fragment(root: Path, name: str = "demo-chart.html", body: str = FRAGMENT) -> Path:
    target = root / name
    target.write_text(body, encoding="utf-8")
    return target


def test_projection_splits_text_and_valid_reference() -> None:
    path = r"C:\work\.atlas\visualize\demo-chart.html"
    text = f"Here is the chart:\n::visualize{json.dumps({'path': path, 'title': 'Demo', 'mode': 'wide'})}\nDone."

    parts = project_gen_ui_references(text, completed=True)

    assert [part.kind for part in parts] == ["text", "ui", "text"]
    assert parts[0].text == "Here is the chart:\n"
    assert parts[1].reference is not None
    assert parts[1].reference.path == path
    assert parts[1].reference.title == "Demo"
    assert parts[1].reference.mode == "wide"
    assert parts[2].text == "\nDone."
    assert "visualize" not in strip_gen_ui_references(text)


def test_projection_ignores_references_inside_code_fences_and_spans() -> None:
    ok_reference = json.dumps({"path": r"C:\work\ok.html"})
    fenced = f"```text\n::visualize{{'path': 'x'}}\n```\n::visualize{ok_reference}"
    parts = project_gen_ui_references(fenced, completed=True)
    assert any(part.kind == "ui" for part in parts)
    # The fenced example stays text, not invalid.
    assert not any(part.kind == "invalid" for part in parts)

    inline = f"Use `::visualize{ok_reference}` as a directive."
    assert all(part.kind == "text" for part in project_gen_ui_references(inline, completed=True))


def test_streaming_reference_is_pending_and_suppressed() -> None:
    path = r"C:\work\.atlas\visualize\demo-chart.html"
    text = f"Intro\n::visualize{json.dumps({'path': path})}"

    parts = project_gen_ui_references(text, completed=False)

    assert [part.kind for part in parts] == ["text", "pending"]
    # A partially written JSON object is also pending, and the raw prefix is not text.
    partial = 'Intro\n::visualize{"path": "C:\\work\\partial'
    assert [part.kind for part in project_gen_ui_references(partial, completed=False)] == ["text", "pending"]
    assert "::visualize" not in "".join(part.text for part in project_gen_ui_references(partial, completed=False))


def test_projection_deduplicates_repeated_source_files() -> None:
    first = r"C:\work\.atlas\visualize\demo-chart.html"
    second = r"C:\work\.atlas\visualize\other.html"
    text = "\n".join(
        [
            f"::visualize{json.dumps({'path': first})}",
            f"::visualize{json.dumps({'path': first, 'title': 'Again'})}",
            f"::visualize{json.dumps({'path': second})}",
        ]
    )
    assert [reference.path for reference in collect_gen_ui_references(text)] == [first, second]


def test_invalid_reference_is_flagged_after_completion() -> None:
    for text in (
        "::visualize{not-json}",
        "::visualize{\"path\":\"relative/path.html\"}",
        "::visualize{\"path\":\"C:\\\\work\\\\Bad_Name.html\"}",
        "::visualize{\"path\":\"C:\\\\work\\\\ok.html\",\"extra\":true}",
    ):
        parts = project_gen_ui_references(text, completed=True)
        assert [part.kind for part in parts] == ["invalid"], text


def test_validate_reference_rejects_traversal_and_non_html() -> None:
    with pytest.raises(GenUiError):
        validate_reference_payload({"path": "C:\\work\\..\\escape.html"})
    with pytest.raises(GenUiError):
        validate_reference_payload({"path": "C:\\work\\chart.txt"})
    assert validate_reference_payload({"path": "C:\\work\\chart-2.html"}).path == "C:\\work\\chart-2.html"


def test_resolve_document_reads_workspace_fragment(tmp_path: Path) -> None:
    target = _write_fragment(tmp_path)
    document = resolve_gen_ui_document(str(tmp_path), str(target))
    assert document.html == FRAGMENT
    assert document.size == len(FRAGMENT.encode("utf-8"))


def test_resolve_document_refuses_parent_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = _write_fragment(tmp_path, "outside.html")
    with pytest.raises(GenUiPathError):
        resolve_gen_ui_document(str(workspace), str(outside))


def test_resolve_document_refuses_full_pages_and_unknown_cdn(tmp_path: Path) -> None:
    full = _write_fragment(tmp_path, "full-page.html", "<!doctype html><html><body>x</body></html>")
    with pytest.raises(GenUiPathError):
        resolve_gen_ui_document(str(tmp_path), str(full))

    bad_cdn = _write_fragment(
        tmp_path,
        "bad-cdn.html",
        '<div>x</div><script src="https://evil.example/x.js"></script>',
    )
    with pytest.raises(GenUiPathError):
        resolve_gen_ui_document(str(tmp_path), str(bad_cdn))


def test_sandbox_document_escapes_state_and_sets_csp() -> None:
    import html as html_lib

    state = {"modelContent": {"</script><script>alert(1)</script>": 1}, "privateContent": None}
    document = build_sandbox_document(FRAGMENT, title="Demo", state=state)
    unescaped = html_lib.unescape(document)
    assert '<meta http-equiv="Content-Security-Policy"' in unescaped
    assert "connect-src 'none'" in unescaped
    assert "\\u003c/script>" in document
    assert "</script><script>alert(1)" not in document
    assert FRAGMENT in document


def test_export_document_wraps_fragment_without_host_bridge() -> None:
    exported = build_export_document(FRAGMENT, "Demo Chart")
    assert exported.startswith("<!doctype html>")
    assert "<title>Demo Chart</title>" in exported
    assert FRAGMENT in exported
    assert "atlas-gen-ui-initial-state" not in exported


def test_state_store_isolates_scopes_and_round_trips(tmp_path: Path) -> None:
    store = GenUiStateStore(tmp_path / "state")
    path_a = r"C:\work\a.html"
    path_b = r"C:\work\b.html"

    store.set(str(tmp_path / "ws"), "session-1", path_a, {"modelContent": {"x": 1}, "privateContent": {"y": 2}})
    store.set(str(tmp_path / "ws"), "session-2", path_b, {"modelContent": "other"})

    assert store.get(str(tmp_path / "ws"), "session-1", path_a)["modelContent"] == {"x": 1}
    assert store.get(str(tmp_path / "ws"), "session-2", path_a) is None
    assert [entry["path"] for entry in store.list(str(tmp_path / "ws"), "session-1")] == [path_a]
    assert store.model_context(str(tmp_path / "ws"), "session-1") == [{"path": path_a, "state": {"x": 1}}]


def test_state_store_rejects_oversized_and_unknown_fields(tmp_path: Path) -> None:
    store = GenUiStateStore(tmp_path / "state")
    with pytest.raises(GenUiError):
        store.set("ws", "s", "C:\\work\\a.html", {"modelContent": "x" * GEN_UI_STATE_MAX_BYTES})
    with pytest.raises(GenUiError):
        store.set("ws", "s", "C:\\work\\a.html", {"unexpected": True})


def test_runtime_resolve_includes_saved_state_and_export(tmp_path: Path) -> None:
    target = _write_fragment(tmp_path)
    runtime = GenUiRuntime(GenUiStateStore(tmp_path / "state"))
    runtime.set_state(str(tmp_path), "s1", str(target), {"modelContent": {"filter": "all"}, "privateContent": None})

    resolved = runtime.resolve(str(tmp_path), "s1", str(target), dark=True)
    assert resolved["state"]["modelContent"] == {"filter": "all"}
    assert "atlas-genui" in resolved["sandboxHtml"]
    assert resolved["height"] == {"default": 240, "max": 10_000}

    exported = runtime.export(str(tmp_path), str(target))
    assert exported["filename"] == "demo-chart.html"
    assert "<!doctype html>" in exported["html"]
