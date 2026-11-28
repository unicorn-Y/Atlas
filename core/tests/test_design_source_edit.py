from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.forge_router import router
from atlas.design import page_signals
from atlas.design.source_edit import (
    SourceEditError,
    apply_source_edits,
    plan_source_edits,
    rollback_source_edits,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_design_env(tmp_path_factory, monkeypatch):
    monkeypatch.delenv("ATLAS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("ATLAS_DESIGN_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("ATLAS_DESIGN_BACKUP_ROOT", str(tmp_path_factory.mktemp("backups")))
    page_signals.SIGNAL_STORE.clear_all()


def _project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "theme.css").write_bytes(
        b":root { --brand: #123456; --space-md: 8px; }\n"
        b".card { color: #123456; padding: 8px; }\n"
        b".muted { color: var(--brand); }\n",
    )
    return tmp_path


def _edit(**overrides):
    edit = {
        "path": "src/theme.css",
        "line": 2,
        "property": "color",
        "token": "--brand",
        "current": "#123456",
    }
    edit.update(overrides)
    return edit


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------- plan/diff
def test_dry_run_returns_original_text_sha256_and_minimal_patch(tmp_path):
    root = _project(tmp_path)
    before = (root / "src" / "theme.css").read_text(encoding="utf-8")

    plan = plan_source_edits(root, [_edit()])

    assert plan["dry_run"] is True
    assert plan["changed"] is True
    assert plan["files_written"] == []
    assert plan["scripts_executed"] == []
    file_plan = plan["files"][0]
    assert file_plan["path"] == "src/theme.css"
    assert file_plan["original_text"] == before
    assert file_plan["original_sha256"] == _sha(before)
    assert file_plan["new_sha256"] == _sha(file_plan["original_text"].replace(
        "color: #123456;", "color: var(--brand);", 1,
    ))
    patch_lines = [line for line in file_plan["patch"].splitlines()
                   if line[:1] in "+-" and line[:3] not in {"---", "+++"}]
    assert patch_lines == [
        "-.card { color: #123456; padding: 8px; }",
        "+.card { color: var(--brand); padding: 8px; }",
    ]
    assert file_plan["edits"] == [{
        "line": 2, "property": "color", "before": "#123456", "after": "var(--brand)",
    }]
    # The plan never writes; the file is byte-identical.
    assert (root / "src" / "theme.css").read_bytes() == before.encode("utf-8")
    assert len(plan["confirm_token"]) == 64


def test_plan_matches_equivalent_color_and_can_omit_line(tmp_path):
    root = _project(tmp_path)
    plan = plan_source_edits(root, [_edit(line=None, current="rgb(18, 52, 86)")])
    assert plan["changed"] is True
    assert plan["files"][0]["edits"][0]["line"] == 2

    spacing = plan_source_edits(root, [_edit(
        line=2, property="padding", token="--space-md", current="8px",
    )])
    assert spacing["files"][0]["edits"][0]["after"] == "var(--space-md)"


def test_plan_leaves_comments_inert(tmp_path):
    root = tmp_path
    (root / "style.css").write_text(
        "/* color: #123456; */\n.card { color: #123456; }\n", encoding="utf-8",
    )
    plan = plan_source_edits(root, [_edit(path="style.css", line=2)])
    patch = plan["files"][0]["patch"]
    assert " /* color: #123456; */" in patch.splitlines()
    assert not any(line.startswith("+/*") for line in patch.splitlines())
    assert "+.card { color: var(--brand); }" in patch.splitlines()


def test_plan_rejects_missing_declaration_and_noop(tmp_path):
    root = _project(tmp_path)
    with pytest.raises(SourceEditError) as missing:
        plan_source_edits(root, [_edit(line=1)])
    assert missing.value.status_code == 422
    assert "no 'color' declaration" in missing.value.message

    with pytest.raises(SourceEditError) as wrong_value:
        plan_source_edits(root, [_edit(current="#ffffff")])
    assert "not the expected value" in wrong_value.value.message

    with pytest.raises(SourceEditError):
        plan_source_edits(root, [])
    with pytest.raises(SourceEditError):
        plan_source_edits(root, [_edit(property="content", token="--brand")])
    with pytest.raises(SourceEditError):
        plan_source_edits(root, [_edit(token="javascript:alert(1)")])


# ------------------------------------------------------------------- path auth
def test_path_authorization_rejects_escapes_absolute_and_non_stylesheets(tmp_path):
    root = _project(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.css"
    outside.write_text(".x { color: #123456; }", encoding="utf-8")
    try:
        for path in (
            "../" + outside.name,
            str(outside),
            "/etc/passwd",
            "src/../../outside.css",
        ):
            with pytest.raises(SourceEditError) as rejected:
                plan_source_edits(root, [_edit(path=path)])
            assert rejected.value.status_code in {403, 422}

        with pytest.raises(SourceEditError) as non_stylesheet:
            plan_source_edits(root, [_edit(path="src/App.tsx")])
        assert "stylesheet" in non_stylesheet.value.message
    finally:
        outside.unlink(missing_ok=True)


def test_path_authorization_rejects_symlinks(tmp_path):
    root = _project(tmp_path)
    link = root / "linked.css"
    target = root / "src" / "theme.css"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform")
    with pytest.raises(SourceEditError) as rejected:
        plan_source_edits(root, [_edit(path="linked.css")])
    assert "symlink" in rejected.value.message


# ----------------------------------------------------------------------- apply
def test_apply_requires_confirm_token(tmp_path):
    root = _project(tmp_path)
    before = (root / "src" / "theme.css").read_bytes()
    with pytest.raises(SourceEditError) as missing:
        apply_source_edits(root, [_edit()], confirm="")
    assert missing.value.status_code == 409
    with pytest.raises(SourceEditError) as tampered:
        apply_source_edits(root, [_edit()], confirm="0" * 64)
    assert tampered.value.status_code == 409
    assert (root / "src" / "theme.css").read_bytes() == before


def test_apply_rejects_when_file_changed_after_preview(tmp_path):
    root = _project(tmp_path)
    plan = plan_source_edits(root, [_edit()])
    target = root / "src" / "theme.css"
    # Same declaration and line, different bytes: hash-gated, not text-gated.
    target.write_bytes(target.read_bytes().replace(b".card { color:", b".card {  color:"))
    with pytest.raises(SourceEditError) as conflict:
        apply_source_edits(root, [_edit()], confirm=plan["confirm_token"])
    assert conflict.value.status_code == 409
    assert "confirm token" in conflict.value.message


def test_apply_rejects_expected_sha_mismatch(tmp_path):
    root = _project(tmp_path)
    plan = plan_source_edits(root, [_edit()])
    with pytest.raises(SourceEditError) as conflict:
        apply_source_edits(
            root, [_edit()], confirm=plan["confirm_token"],
            expected_sha256={"src/theme.css": "f" * 64},
        )
    assert conflict.value.status_code == 409
    assert "sha256 mismatch" in conflict.value.message


def test_apply_writes_backs_up_and_rollback_restores(tmp_path):
    root = _project(tmp_path)
    before = (root / "src" / "theme.css").read_text(encoding="utf-8")
    plan = plan_source_edits(root, [_edit()])

    applied = apply_source_edits(root, plan_edits := [_edit()], confirm=plan["confirm_token"])
    after = (root / "src" / "theme.css").read_text(encoding="utf-8")
    assert applied["changed"] is True
    assert applied["confirmed"] is True
    assert applied["files_written"] == ["src/theme.css"]
    assert after == plan["files"][0]["original_text"].replace(
        "color: #123456;", "color: var(--brand);", 1,
    )
    assert "var(--brand)" in after and "color: #123456;" not in after.splitlines()[1]
    assert applied["transaction_id"]
    assert Path(applied["backup_dir"]).is_dir()
    assert (Path(applied["backup_dir"]) / "meta.json").is_file()
    assert (Path(applied["backup_dir"]) / "original" / "src" / "theme.css").read_text(
        encoding="utf-8",
    ) == before
    assert applied["scripts_executed"] == []
    assert plan_edits == [_edit()]

    rolled = rollback_source_edits(root, applied["transaction_id"])
    assert rolled["restored"] == ["src/theme.css"]
    assert rolled["skipped"] == []
    assert (root / "src" / "theme.css").read_text(encoding="utf-8") == before


def test_rollback_refuses_later_changes_without_force(tmp_path):
    root = _project(tmp_path)
    plan = plan_source_edits(root, [_edit()])
    applied = apply_source_edits(root, [_edit()], confirm=plan["confirm_token"])
    target = root / "src" / "theme.css"
    target.write_text(target.read_text(encoding="utf-8") + "\n.extra { color: red; }\n",
                      encoding="utf-8")

    with pytest.raises(SourceEditError) as conflict:
        rollback_source_edits(root, applied["transaction_id"])
    assert conflict.value.status_code == 409
    assert "refusing to overwrite" in conflict.value.message
    assert ".extra" in target.read_text(encoding="utf-8")

    forced = rollback_source_edits(root, applied["transaction_id"], force=True)
    assert forced["restored"] == ["src/theme.css"]
    assert ".extra" not in target.read_text(encoding="utf-8")

    with pytest.raises(SourceEditError):
        rollback_source_edits(root, "../../etc")
    with pytest.raises(SourceEditError) as unknown:
        rollback_source_edits(root, "does-not-exist")
    assert unknown.value.status_code == 404


def test_multi_file_plan_is_all_or_nothing(tmp_path):
    root = _project(tmp_path)
    (root / "src" / "extra.css").write_text(".tag { padding: 8px; }\n", encoding="utf-8")
    edits = [
        _edit(),
        _edit(path="src/extra.css", line=1, property="padding", token="--space-md"),
        _edit(path="src/extra.css", line=1, property="color", token="--brand"),
    ]
    with pytest.raises(SourceEditError):
        plan_source_edits(root, edits)
    assert "color: #123456" in (root / "src" / "theme.css").read_text(encoding="utf-8")
    assert "padding: 8px" in (root / "src" / "extra.css").read_text(encoding="utf-8")


# ----------------------------------------------------------------------- router
def _client(*roots: Path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if roots:
        app.state.design_allowed_roots = [str(root) for root in roots]
    return TestClient(app)


def _apply_body(root: Path, **overrides):
    body = {"project_path": str(root), "edits": [_edit()]}
    body.update(overrides)
    return body


def test_apply_route_defaults_to_dry_run_then_applies_and_rolls_back(tmp_path):
    root = _project(tmp_path)
    before = (root / "src" / "theme.css").read_text(encoding="utf-8")
    client = _client(root)

    dry = client.post("/api/forge/design/apply", json=_apply_body(root))
    assert dry.status_code == 200, dry.text
    preview = dry.json()
    assert preview["dry_run"] is True
    assert preview["files"][0]["original_text"] == before
    assert preview["files"][0]["patch"]
    assert preview["files"][0]["original_sha256"]
    assert preview["confirm_token"]
    assert ".card { color: #123456;" in (root / "src" / "theme.css").read_text(encoding="utf-8")

    unconfirmed = client.post("/api/forge/design/apply", json=_apply_body(root, dry_run=False))
    assert unconfirmed.status_code == 409

    applied = client.post("/api/forge/design/apply", json=_apply_body(
        root,
        dry_run=False,
        confirm=preview["confirm_token"],
        expected_sha256={"src/theme.css": preview["files"][0]["original_sha256"]},
    ))
    assert applied.status_code == 200, applied.text
    transaction_id = applied.json()["transaction_id"]
    assert applied.json()["files_written"] == ["src/theme.css"]
    assert "color: var(--brand);" in (root / "src" / "theme.css").read_text(encoding="utf-8")

    rejected_rollback = client.post("/api/forge/design/rollback", json={
        "project_path": str(root), "transaction_id": transaction_id,
    })
    assert rejected_rollback.status_code == 409

    rolled = client.post("/api/forge/design/rollback", json={
        "project_path": str(root), "transaction_id": transaction_id, "confirm": True,
    })
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["restored"] == ["src/theme.css"]
    assert (root / "src" / "theme.css").read_text(encoding="utf-8") == before


def test_apply_route_authorizes_project_root(tmp_path):
    allowed = _project(tmp_path / "allowed")
    outside = _project(tmp_path / "outside")
    client = _client(allowed)
    for body in (
        _apply_body(outside),
        {"project_path": str(outside), "dry_run": False, "edits": [_edit()]},
    ):
        response = client.post("/api/forge/design/apply", json=body)
        assert response.status_code == 403
    rollback = client.post("/api/forge/design/rollback", json={
        "project_path": str(outside), "transaction_id": "x", "confirm": True,
    })
    assert rollback.status_code == 403


def test_apply_route_returns_409_when_confirmation_is_stale(tmp_path):
    root = _project(tmp_path)
    client = _client(root)
    preview = client.post("/api/forge/design/apply", json=_apply_body(root)).json()
    target = root / "src" / "theme.css"
    target.write_bytes(target.read_bytes().replace(b".card { color:", b".card {  color:"))
    response = client.post("/api/forge/design/apply", json=_apply_body(
        root, dry_run=False, confirm=preview["confirm_token"],
    ))
    assert response.status_code == 409
    assert "confirm token" in response.json()["detail"]


# ---------------------------------------------------------------------- signals
def _signal(**overrides):
    event = {"type": "click", "target": "#cta", "text": "Buy", "ts": 1_700_000_000_000}
    event.update(overrides)
    return event


def test_signal_ingestion_redacts_inputs_and_free_text():
    result = page_signals.ingest_signals("sig-redact", [
        _signal(text="mail me at a@b.com token=supersecret 123456789"),
        {"type": "input", "target": "#password", "input_type": "password",
         "field": "password", "value": "hunter2", "value_length": 7},
        {"type": "dom_mutation", "target": 'button[data-email="a@b.com"]',
         "attributes": ["class", "data-state"], "added": 2, "removed": 1},
        {"type": "layout_shift", "value": 0.25, "sources": ['div[data-x="secret"]']},
        {"type": "long_task", "duration": 120.5, "name": "hydrate-123456"},
        {"type": "performance", "metric": "fcp", "value": 320.5},
        {"type": "bogus", "text": "ignored"},
    ])

    assert result["accepted"] == 6
    assert result["dropped"] == 1
    click = result["events"][0]
    assert "a@b.com" not in click["text"]
    assert "[email]" in click["text"] and "[number]" in click["text"]
    assert "supersecret" not in click["text"]
    input_event = result["events"][1]
    assert "value" not in input_event
    assert input_event["field"] == "[redacted]"
    assert input_event["value_length"] == 7
    assert input_event["redacted"] is True
    mutation = result["events"][2]
    assert mutation["attributes"] == ["class", "data-state"]
    assert 'a@b.com' not in mutation["target"]
    assert result["events"][3]["sources"] == ["div[data-x]"]
    assert result["summary"]["layout_shift_total"] == 0.25
    assert result["summary"]["long_task_count"] == 1
    assert result["summary"]["performance"] == {"fcp": 320.5}
    assert result["summary"]["redacted_inputs"] is True


def test_signal_batch_is_capped_and_type_limited():
    events = []
    for index in range(120):
        events.append({"type": "dom_mutation", "added": 1, "ts": 1_700_000_000_000 + index})
    for index in range(40):
        events.append({"type": "layout_shift", "value": 0.01, "ts": 1_700_000_000_100 + index})
    for index in range(40):
        events.append({"type": "long_task", "duration": 60, "ts": 1_700_000_000_200 + index})
    for index in range(50):
        events.append(_signal(ts=1_700_000_000_300 + index))
    result = page_signals.ingest_signals("sig-limit", events)
    assert result["accepted"] == page_signals.MAX_BATCH_EVENTS
    assert result["stored"] == page_signals.MAX_BATCH_EVENTS
    # The batch is truncated to the global cap before clicks get a quota.
    assert result["summary"]["counts"]["click"] == 0
    assert result["summary"]["counts"]["dom_mutation"] == 120

    overflow = page_signals.ingest_signals(
        "sig-limit-type", [_signal(ts=1_700_000_000_000 + index) for index in range(80)],
    )
    assert overflow["accepted"] == page_signals.TYPE_LIMITS["click"]
    assert overflow["dropped"] == 80 - page_signals.TYPE_LIMITS["click"]

    snapshot = page_signals.session_snapshot("sig-limit")
    assert len(snapshot["timeline"]) == page_signals.MAX_TIMELINE
    assert snapshot["limits"]["max_batch_events"] == page_signals.MAX_BATCH_EVENTS


def test_signal_store_is_bounded_and_throttles():
    clock = {"now": 100.0}
    store = page_signals.SignalStore(
        clock=lambda: clock["now"], max_events_per_window=30,
        max_session_events=50, max_sessions=2,
    )
    first = store.ingest("a", [{"type": "dom_mutation", "added": 1} for _ in range(40)])
    assert first["accepted"] == 30
    assert first["throttled"] == 10
    assert first["stored"] == 30
    clock["now"] += 2
    for index in range(5):
        store.ingest(f"s{index}", [{"type": "dom_mutation", "added": 1}])
    assert len(store._sessions) == 2  # oldest sessions are purged
    assert store.clear("s4") is True
    assert store.clear("s4") is False


def test_signal_session_ids_are_validated():
    with pytest.raises(ValueError):
        page_signals.ingest_signals("../etc/passwd", [_signal()])
    with pytest.raises(ValueError):
        page_signals.ingest_signals("", [_signal()])


def test_signal_routes_ingest_summarize_and_clear(tmp_path):
    client = _client(tmp_path)
    body = {
        "session_id": "sig-route-1",
        "events": [
            _signal(text="a@b.com 123456"),
            {"type": "layout_shift", "value": 0.1, "ts": 1_700_000_000_001},
            {"type": "input", "target": "#email", "value_length": 11, "field": "email"},
        ],
    }
    posted = client.post("/api/forge/design/signals", json=body)
    assert posted.status_code == 200, posted.text
    payload = posted.json()
    assert payload["accepted"] == 3
    assert "[email]" in payload["events"][0]["text"]
    assert payload["summary"]["layout_shift_total"] == 0.1

    read = client.get("/api/forge/design/signals/sig-route-1")
    assert read.status_code == 200
    assert read.json()["stored"] == 3
    assert read.json()["summary"]["inputs"] == 1

    invalid = client.post("/api/forge/design/signals", json={
        "session_id": "bad id with spaces", "events": [],
    })
    assert invalid.status_code == 422

    oversized = client.post("/api/forge/design/signals", json={
        "session_id": "sig-route-2",
        "events": [_signal() for _ in range(page_signals.MAX_BATCH_EVENTS + 1)],
    })
    assert oversized.status_code == 422

    cleared = client.delete("/api/forge/design/signals/sig-route-1")
    assert cleared.status_code == 200
    assert cleared.json()["cleared"] is True
    assert client.get("/api/forge/design/signals/sig-route-1").json()["stored"] == 0


def test_trusted_workspace_is_an_allowed_design_root(tmp_path, monkeypatch):
    """The normal trust store, not a test-only app.state override, authorizes edits."""
    import json
    from types import SimpleNamespace

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = _project(workspace)
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    (db_dir / "trusted-workspaces.json").write_text(
        json.dumps({str(root): True}), encoding="utf-8",
    )
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(db_path=db_dir / "atlas.sqlite"),
    )

    client = _client()  # no design_allowed_roots injected
    response = client.post("/api/forge/design/apply", json=_apply_body(root))

    assert response.status_code == 200, response.text
    assert response.json()["dry_run"] is True
