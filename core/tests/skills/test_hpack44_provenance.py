"""HPACK-44 provenance ledger tests: hash chain, corruption, concurrency, export."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atlas.skills.provenance import (
    LedgerCorruptError,
    SkillProvenanceLedger,
)

pytestmark = pytest.mark.unit


def _ledger(tmp_path: Path) -> SkillProvenanceLedger:
    return SkillProvenanceLedger(tmp_path / "skills", clock=lambda: 0.0)


def test_append_chain_latest_classify_and_export(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    first = ledger.append(
        "demo-skill", "install", source="hub", source_url="https://example.invalid/demo",
        revision="r1", digest="a" * 64,
    )
    second = ledger.append(
        "demo-skill", "update", source="github", revision="r2", digest="b" * 64,
    )
    third = ledger.append("demo-skill", "uninstall", source="github")
    assert first.prev == ""
    assert first.recorded_at == "1970-01-01T00:00:00+00:00"
    lines = (tmp_path / "skills" / "skills-provenance.jsonl").read_bytes().split(b"\n")
    assert second.prev == hashlib.sha256(lines[0]).hexdigest()
    assert third.prev == hashlib.sha256(lines[1]).hexdigest()
    assert ledger.latest("demo-skill").event == "uninstall"
    assert ledger.classify("demo-skill") == "github"
    assert ledger.verify_chain() == {"ok": True, "entries": 3, "broken_at": None}
    assert [record.event for record in ledger.entries()] == ["install", "update", "uninstall"]
    assert [record.event for record in ledger.entries("demo-skill")] == [
        "install", "update", "uninstall",
    ]
    exported = ledger.export()
    assert exported["entries"] == 3
    assert exported["skills"]["demo-skill"]["classification"] == "github"
    assert exported["skills"]["demo-skill"]["latest"]["event"] == "uninstall"
    assert exported["chain"]["ok"] is True


def test_invalid_arguments_raise_value_error(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    with pytest.raises(ValueError):
        ledger.append("Bad_Name", "install", source="hub")
    with pytest.raises(ValueError):
        ledger.append("demo-skill", "explode", source="hub")
    with pytest.raises(ValueError):
        ledger.append("demo-skill", "install", source="mystery")
    with pytest.raises(ValueError):
        ledger.append("demo-skill", "install", source="hub", actor="")


def test_tampered_middle_line_breaks_chain_at_exact_index(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.append("skill-a", "install", source="hub")
    ledger.append("skill-b", "install", source="hub")
    ledger.append("skill-c", "install", source="hub")
    path = tmp_path / "skills" / "skills-provenance.jsonl"
    lines = path.read_bytes().split(b"\n")
    tampered = json.loads(lines[1])
    tampered["actor"] = "mallory"
    lines[1] = json.dumps(tampered, ensure_ascii=False, sort_keys=True).encode("utf-8")
    path.write_bytes(b"\n".join(lines))
    assert ledger.verify_chain() == {"ok": False, "entries": 2, "broken_at": 2}


def test_bad_json_line_raises_on_read_and_chain(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.append("skill-a", "install", source="hub")
    path = tmp_path / "skills" / "skills-provenance.jsonl"
    with path.open("ab") as handle:
        handle.write(b"{not-json\n")
    with pytest.raises(LedgerCorruptError):
        ledger.entries()
    assert ledger.verify_chain() == {"ok": False, "entries": 1, "broken_at": 1}


def test_concurrent_appends_keep_lines_and_chain_intact(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)

    def append_many(thread_index: int) -> None:
        for index in range(10):
            ledger.append(
                f"skill-{thread_index}-{index}",
                "install",
                source="hub",
                revision=str(index),
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append_many, range(4)))
    records = ledger.entries()
    assert len(records) == 40
    assert len({record.name for record in records}) == 40
    assert ledger.verify_chain() == {"ok": True, "entries": 40, "broken_at": None}
    path = tmp_path / "skills" / "skills-provenance.jsonl"
    for line in path.read_bytes().split(b"\n"):
        if line:
            parsed = json.loads(line)
            assert set(parsed) >= {"name", "event", "source", "prev"}


def test_empty_ledger_is_valid(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    assert ledger.entries() == []
    assert ledger.latest("demo-skill") is None
    assert ledger.classify("demo-skill") == "unknown"
    assert ledger.verify_chain() == {"ok": True, "entries": 0, "broken_at": None}


def test_append_after_missing_trailing_newline_keeps_records_separate(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.append("skill-a", "install", source="hub")
    path = tmp_path / "skills" / "skills-provenance.jsonl"
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    ledger.append("skill-b", "install", source="hub")
    records = ledger.entries()
    assert [record.name for record in records] == ["skill-a", "skill-b"]
    assert ledger.verify_chain() == {"ok": True, "entries": 2, "broken_at": None}
