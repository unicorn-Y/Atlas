from __future__ import annotations

from pathlib import Path

from atlas.lsp.presentation import present_locations


def test_present_locations_normalizes_links_groups_workspace_paths_and_bounds(tmp_path: Path):
    workspace = tmp_path / "fixture-project"
    source = workspace / "src" / "module.py"
    source.parent.mkdir(parents=True)
    source.write_text("def target():\n    return 1\n", encoding="utf-8")
    outside = tmp_path / "external.py"
    outside.write_text("def external(): pass\n", encoding="utf-8")

    result = present_locations([
        {"targetUri": source.as_uri(), "targetRange": {"start": {"line": 0, "character": 0}},
         "targetSelectionRange": {"start": {"line": 1, "character": 4}}},
        {"uri": source.as_uri(), "range": {"start": {"line": 1, "character": 11}}},
        {"uri": outside.as_uri(), "range": {"start": {"line": 0, "character": 3}}},
    ], str(workspace), max_locations=2)

    assert result["kind"] == "locations"
    assert result["total"] == 3
    assert result["omitted"] == 1
    assert [item["path"] for item in result["locations"]] == ["src/module.py", "src/module.py"]
    # LocationLink prefers the selection range over the broad target range.
    assert (result["locations"][0]["line"], result["locations"][0]["character"]) == (2, 5)
    assert "src/module.py:2:5" in result["text"]
    assert "1 more locations omitted" in result["text"]


def test_present_locations_limits_render_and_ignores_malformed_payloads(
    tmp_path: Path,
):
    long_name = "x" * 80
    target = tmp_path / f"{long_name}.py"
    target.write_text("pass\n", encoding="utf-8")
    result = present_locations([
        {"uri": target.as_uri(), "range": {"start": {"line": 0, "character": 0}}},
        {"uri": "file:///bad", "range": {"start": {"line": "0", "character": 2}}},
        None,
    ], str(tmp_path), max_result_chars=60)

    assert result["total"] == 1
    assert result["truncated"] is True
    assert len(result["text"]) <= 60


def test_present_locations_handles_empty_and_validates_caps():
    assert present_locations(None, ".")["text"] == "No results."
    try:
        present_locations([], ".", max_locations=0)
    except ValueError as error:
        assert "positive integer" in str(error)
    else:
        raise AssertionError("zero location limit should fail")
