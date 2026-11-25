"""HPACK-41: schema digest/validation, redacted live logs, redacted results.

The live-log probes write real secret-shaped text to a real file and assert the
on-disk bytes no longer contain the raw secrets. Atlas's redactor masks
``sk-proj-...`` and ``API_KEY=...`` outright; a ``Bearer`` token needs at least
20 opaque characters (the deliberate prose floor), so the probe uses a 24-char
token rather than the 3-char example, which the redactor intentionally leaves
alone.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import pytest

from atlas.subagents.output_schema import (
    WITHHELD_LINE,
    RedactedLiveLog,
    describe_contract,
    record_completion,
    redact_result,
    schema_digest,
    validate_structured_output,
)

pytestmark = pytest.mark.unit

SK_SECRET = "sk-proj-abc123456789012345678901234567890"
BEARER_SECRET = "abcdefghij0123456789xyz"  # 24 chars: above Atlas' 20-char bearer floor
ENV_SECRET = "supersecretvalue123"


def test_schema_digest_is_order_independent_and_validates() -> None:
    first = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
    second = {"properties": {"name": {"type": "string"}}, "required": ["name"], "type": "object"}
    assert schema_digest(None) == ""
    assert schema_digest(first) == schema_digest(second)
    assert schema_digest(first).startswith("sha256:")
    # A JSON-string schema is accepted through the one coercion owner.
    assert schema_digest(json.dumps(first)) == schema_digest(first)
    with pytest.raises(ValueError, match="output_schema"):
        schema_digest({"type": 5})
    with pytest.raises(ValueError, match="output_schema"):
        schema_digest("not-json")


def test_validate_structured_output_returns_parsed_and_bounded_diagnostics() -> None:
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["name", "count"],
        "additionalProperties": False,
    }
    ok, diagnostics, parsed = validate_structured_output(
        '结果如下：\n```json\n{"name": "atlas", "count": 2}\n```', schema
    )
    assert ok is True
    assert diagnostics == []
    assert parsed == {"name": "atlas", "count": 2}

    ok, diagnostics, parsed = validate_structured_output(
        '{"name": "atlas", "count": "two"}', schema
    )
    assert ok is False
    assert parsed is None
    assert any("count" in item for item in diagnostics)

    many = {
        "type": "object",
        "properties": {f"f{index}": {"type": "string"} for index in range(15)},
        "required": [f"f{index}" for index in range(15)],
    }
    ok, diagnostics, parsed = validate_structured_output("{}", many)
    assert ok is False and parsed is None
    assert len(diagnostics) == 10  # bounded retry payload

    ok, diagnostics, parsed = validate_structured_output("", schema)
    assert ok is False and parsed is None
    assert "空" in diagnostics[0]

    ok, diagnostics, parsed = validate_structured_output("{}", {"type": 5})
    assert ok is False and parsed is None
    assert "JSON Schema" in diagnostics[0]


def test_describe_contract_is_readable_and_rejects_missing_schema() -> None:
    text = describe_contract(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}, "tags": {"type": "array"}},
            "required": ["name"],
            "additionalProperties": False,
        }
    )
    assert "结构化输出契约" in text
    assert "必需字段：name" in text
    assert "name（必需）" in text
    assert "不允许额外字段" in text
    with pytest.raises(ValueError):
        describe_contract(None)


def test_live_log_redacts_real_secret_shapes_on_disk(tmp_path: Path) -> None:
    log = RedactedLiveLog(
        "deleg_hpack41", 0, root=tmp_path / "live", goal=f"目标 {SK_SECRET}"
    )
    assert log.write(
        "assistant",
        f"key={SK_SECRET} token=Bearer {BEARER_SECRET} API_KEY={ENV_SECRET}",
    )
    assert log.write("tool", f"Authorization: Bearer {BEARER_SECRET}")
    assert log.write("result", "ok")
    disk = log.path.read_text(encoding="utf-8")

    for secret in (SK_SECRET, BEARER_SECRET, ENV_SECRET):
        assert secret not in disk
    assert "sk-pro" in disk  # the masked head/tail form survived
    assert "***" in disk
    payload_lines = [
        line
        for line in disk.splitlines()
        if "assistant" in line or "tool" in line or "result" in line
    ]
    assert len(payload_lines) == 3
    assert all(line.count("|") == 1 for line in payload_lines)  # one line per event
    tail = log.tail(2)
    assert "result" in tail and "tool" in tail
    for secret in (SK_SECRET, BEARER_SECRET, ENV_SECRET):
        assert secret not in tail


def test_live_log_truncates_to_one_line(tmp_path: Path) -> None:
    log = RedactedLiveLog("deleg_truncate", 1, root=tmp_path)
    assert log.write("assistant", "word " * 1000, limit=80)
    disk = log.path.read_text(encoding="utf-8")
    payload = [line for line in disk.splitlines() if "assistant" in line]
    assert len(payload) == 1
    assert "…(+" in payload[0]
    assert len(payload[0]) < 200


def test_live_log_withholds_lines_when_redaction_fails(tmp_path: Path) -> None:
    def broken(_text: str) -> str:
        raise RuntimeError("redaction backend down")

    def unavailable(_text: str):
        return None

    raising = RedactedLiveLog("deleg_redactor_down", 0, root=tmp_path, redactor=broken)
    returning_none = RedactedLiveLog(
        "deleg_redactor_down", 1, root=tmp_path, redactor=unavailable
    )
    assert raising.write("assistant", f"API_KEY={ENV_SECRET}")
    assert returning_none.write("assistant", f"token {SK_SECRET}")
    for log in (raising, returning_none):
        disk = log.path.read_text(encoding="utf-8")
        assert WITHHELD_LINE in disk
        assert ENV_SECRET not in disk
        assert SK_SECRET not in disk


def test_prune_removes_only_stale_entries_under_its_own_root(tmp_path: Path) -> None:
    root = tmp_path / "live"
    old_dir = root / "deleg_old"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "task-0.log"
    old_file.write_text("old\n", encoding="utf-8")
    stale = time.time() - 8 * 86400
    os.utime(old_file, (stale, stale))
    os.utime(old_dir, (stale, stale))

    new_dir = root / "deleg_new"
    new_dir.mkdir(parents=True)
    (new_dir / "task-0.log").write_text("new\n", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("keep me", encoding="utf-8")
    os.utime(outside, (stale, stale))

    log = RedactedLiveLog("deleg_new", 0, root=root)
    removed = log.prune(max_age_days=7)
    assert removed == 1
    assert not old_dir.exists()
    assert new_dir.exists()
    assert outside.read_text(encoding="utf-8") == "keep me"


def test_redact_result_preserves_shape_and_removes_secrets() -> None:
    schema = {
        "type": "object",
        "properties": {
            "api_key": {"type": "string"},
            "nested": {"type": "object"},
            "items": {"type": "array"},
        },
        "required": ["api_key", "nested", "items"],
    }
    result = {
        "api_key": "plain-readable-password",
        "nested": {"Authorization": f"Bearer {BEARER_SECRET}", "note": f"key {SK_SECRET}"},
        "items": [SK_SECRET, "safe text"],
        "count": 3,
    }
    cleaned = redact_result(result, schema)
    assert set(cleaned) == set(result)
    assert cleaned["api_key"] == "***"
    assert cleaned["nested"]["Authorization"] == "***"
    assert cleaned["count"] == 3
    assert isinstance(cleaned["items"], list) and len(cleaned["items"]) == 2
    dumped = json.dumps(cleaned, ensure_ascii=False)
    for secret in ("plain-readable-password", BEARER_SECRET, SK_SECRET):
        assert secret not in dumped
    assert redact_result("text with API_KEY=secret-value") == "text with API_KEY=***"
    with pytest.raises(ValueError, match="output_schema"):
        redact_result(result, {"type": 5})


def test_record_completion_writes_a_redacted_audit_event() -> None:
    from atlas.diagnostic_store import list_audit_events

    marker = f"hpack41-{uuid.uuid4().hex[:10]}"
    assert record_completion(
        marker,
        "completed",
        attempts=2,
        backend="atlas",
        output_schema_digest="sha256:test",
        error=f"API_KEY={ENV_SECRET}",
        result={"api_key": ENV_SECRET, "ok": True},
    )
    rows = list_audit_events(marker)
    assert rows, "the completion audit row is missing"
    row = rows[0]
    assert row["category"] == "delegation"
    assert row["action"] == f"completion:{marker}"
    assert row["outcome"] == "completed"
    details = json.dumps(row["details"], ensure_ascii=False)
    assert ENV_SECRET not in details
    assert row["details"]["attempts"] == 2
