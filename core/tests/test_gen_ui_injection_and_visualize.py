"""Gen UI model-context injection and the visualization → ::visualize bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.genui import (
    GenUiReference,
    GenUiRuntime,
    GenUiStateStore,
    assert_html_fragment,
    build_gen_ui_model_context,
    validate_reference_payload,
)


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GenUiRuntime:
    runtime = GenUiRuntime(GenUiStateStore(tmp_path / "state"))
    monkeypatch.setattr("atlas.genui.runtime.get_gen_ui_runtime", lambda: runtime)
    return runtime


def test_model_context_is_injected_only_for_the_matching_local_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    workspace = str(tmp_path)
    runtime.set_state(workspace, "session-a", "C:/w/.atlas/visualize/flow.html",
                      {"modelContent": {"range": "2024"}, "privateContent": {"scroll": 1}})
    runtime.set_state(workspace, "session-b", "C:/w/.atlas/visualize/other.html",
                      {"modelContent": {"range": "2023"}, "privateContent": None})

    block = build_gen_ui_model_context(workspace, "session-a")

    assert "flow.html" in block
    assert "2024" in block
    assert "other.html" not in block
    assert build_gen_ui_model_context(workspace, "missing") == ""
    assert build_gen_ui_model_context("ssh://remote/host", "session-a") == ""
    assert build_gen_ui_model_context(workspace, "") == ""


def test_model_context_skips_pages_without_model_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    runtime.set_state(str(tmp_path), "session-a", "C:/w/.atlas/visualize/ui-only.html",
                      {"modelContent": None, "privateContent": {"tab": 2}})

    assert build_gen_ui_model_context(str(tmp_path), "session-a") == ""


def test_render_chart_fragment_is_a_valid_gen_ui_fragment() -> None:
    from atlas.tools.workspace_workflows import _render_chart, _render_chart_fragment

    rows = [("A", 3.0), ("B", 5.0)]
    fragment = _render_chart_fragment("bar", "Demo", rows, "desc")
    assert_html_fragment(fragment)  # must not raise: fragment-only contract
    page = _render_chart("bar", "Demo", rows, "desc")
    assert page.startswith("<!doctype html>")
    assert fragment in page


def test_visualization_writes_fragment_and_returns_directive(tmp_path: Path) -> None:
    from atlas.tools.workspace_workflows import _visualization

    runtime = SimpleNamespace(workspace=str(tmp_path), permission_mode="full_access")
    result = asyncio.run(_visualization({
        "kind": "bar", "title": "Revenue", "description": "2024",
        "data": [{"label": "Q1", "value": 10}, {"label": "Q2", "value": 12}],
    }, runtime))

    assert result["is_error"] is False
    data = result["data"]
    fragment_path = Path(data["visualize_path"])
    assert fragment_path.is_file()
    assert fragment_path.parent.name == "visualize"
    assert_html_fragment(fragment_path.read_text(encoding="utf-8"))
    assert Path(data["path"]).is_file()
    assert data["directive"].startswith("::visualize")
    reference = validate_reference_payload(
        json.loads(data["directive"][len("::visualize"):]),
    )
    assert reference == GenUiReference(path=str(fragment_path), title="Revenue")