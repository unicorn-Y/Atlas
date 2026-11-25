"""HPACK-29 A/B harness: two arms isolated by PYTHONPATH, real child processes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.evals.ab_eval import (
    TASKS,
    main,
    read_trace,
    report,
    run_arm,
)

pytestmark = pytest.mark.unit

FIXED_SUPPORT = '''\
def resolve_value() -> str:
    return "OK_4419"


def fetch(key: str) -> dict:
    return {"value": "OK_FETCH", "key": key}


def build_payload() -> dict:
    return {"status": "OK_BYTES", "rows": ["ok"]}
'''

BUGGY_SUPPORT = '''\
def resolve_value() -> str:
    raise RuntimeError("value not found")


def fetch(key: str) -> dict:
    raise RuntimeError("tool failed: " + key)


def build_payload() -> dict:
    return {"status": "OK_BYTES", "rows": ["pad" * 40 for _ in range(40)]}
'''


def _arm(root: Path, name: str, support_source: str) -> Path:
    arm_dir = root / name
    arm_dir.mkdir(parents=True)
    (arm_dir / "abeval_support.py").write_text(support_source, encoding="utf-8")
    return arm_dir


def _meta(out_root: Path, model: str, arm: str) -> Path:
    return out_root / "results" / model.replace("/", "_") / arm / "meta.jsonl"


def _meta_rows(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def test_two_arms_run_real_subprocesses_and_resume_by_run_id(tmp_path):
    baseline = _arm(tmp_path / "arms", "baseline", BUGGY_SUPPORT)
    fixes = _arm(tmp_path / "arms", "fixes", FIXED_SUPPORT)
    out_root = tmp_path / "out"

    baseline_records = run_arm("baseline", "demo/model", 1, baseline, out_root)

    assert [record["run_id"] for record in baseline_records] == [
        f"{name}-r0" for name in TASKS
    ]
    by_task = {record["task"]: record for record in baseline_records}
    assert by_task["resolve_value"]["success"] is False
    assert by_task["resolve_value"]["tool_errors"] == 1
    assert by_task["retry_after_error"]["success"] is False
    assert by_task["retry_after_error"]["tool_calls"] == 3
    assert by_task["retry_after_error"]["retry_after_error"] == 2
    assert by_task["payload_budget"]["success"] is True
    assert by_task["payload_budget"]["tool_bytes"] > 2000
    assert all(record["wall_s"] > 0 for record in baseline_records)

    meta = _meta(out_root, "demo/model", "baseline")
    assert len(_meta_rows(meta)) == 3
    fields = {"llm_calls", "tool_calls", "tool_errors", "retry_after_error", "tool_bytes", "wall_s"}
    assert fields.issubset(_meta_rows(meta)[0])

    # Resume: every run_id is already recorded, so no child process is launched.
    assert run_arm("baseline", "demo/model", 1, baseline, out_root) == []
    assert len(_meta_rows(meta)) == 3

    fixes_records = run_arm("fixes", "demo/model", 1, fixes, out_root)
    fixes_by_task = {record["task"]: record for record in fixes_records}
    assert fixes_by_task["resolve_value"]["success"] is True
    assert fixes_by_task["retry_after_error"]["tool_calls"] == 1
    assert fixes_by_task["retry_after_error"]["tool_errors"] == 0
    assert fixes_by_task["retry_after_error"]["retry_after_error"] == 0
    assert fixes_by_task["payload_budget"]["tool_bytes"] < by_task["payload_budget"]["tool_bytes"]


def test_report_computes_arm_deltas(tmp_path):
    baseline = _arm(tmp_path / "arms", "baseline", BUGGY_SUPPORT)
    fixes = _arm(tmp_path / "arms", "fixes", FIXED_SUPPORT)
    out_root = tmp_path / "out"
    run_arm("baseline", "demo/model", 1, baseline, out_root)
    run_arm("fixes", "demo/model", 1, fixes, out_root)

    result = report(["demo/model"], out_root=out_root)

    model = result["models"]["demo/model"]
    assert model["totals"]["baseline"]["success_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert model["totals"]["fixes"]["success_rate"] == 1.0
    assert model["delta"]["success_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert model["delta"]["retry_after_error"] < 0
    assert model["delta"]["tool_bytes"] < 0
    assert model["tasks"]["resolve_value"]["baseline"]["n"] == 1


def test_report_deduplicates_repeated_run_ids(tmp_path):
    baseline = _arm(tmp_path / "arms", "baseline", BUGGY_SUPPORT)
    out_root = tmp_path / "out"
    run_arm("baseline", "m", 1, baseline, out_root, only=["payload_budget"])
    meta = _meta(out_root, "m", "baseline")
    duplicate = dict(_meta_rows(meta)[0], success=False, tool_bytes=999)
    with meta.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(duplicate) + "\n")

    result = report(["m"], out_root=out_root)

    totals = result["models"]["m"]["totals"]["baseline"]
    assert totals["n"] == 1
    assert totals["success_rate"] == 0.0
    assert totals["tool_bytes"] == 999


def test_read_trace_accepts_object_jsonl_and_missing_file(tmp_path):
    object_trace = tmp_path / "object.json"
    object_trace.write_text(
        json.dumps(
            {
                "llm_calls": 2,
                "tool_calls": 2,
                "tool_errors": 1,
                "retry_after_error": 1,
                "tool_bytes": 100,
                "wall_s": 1.5,
                "success": True,
            }
        ),
        encoding="utf-8",
    )
    stream_trace = tmp_path / "stream.jsonl"
    stream_trace.write_text(
        '{"llm_calls": 1, "tool_calls": 1}\n'
        "not json\n"
        '{"tool_errors": 1, "retry_after_error": 1, "tool_bytes": 42, "success": true}\n',
        encoding="utf-8",
    )

    assert read_trace(object_trace) == {
        "llm_calls": 2,
        "tool_calls": 2,
        "tool_errors": 1,
        "retry_after_error": 1,
        "tool_bytes": 100,
        "wall_s": 1.5,
        "success": True,
    }
    streamed = read_trace(stream_trace)
    assert streamed["llm_calls"] == 1
    assert streamed["tool_errors"] == 1
    assert streamed["tool_bytes"] == 42
    assert streamed["success"] is True
    assert read_trace(tmp_path / "absent.json")["success"] is False


def test_only_filter_and_unknown_arm(tmp_path):
    arm_dir = _arm(tmp_path / "arms", "baseline", BUGGY_SUPPORT)
    records = run_arm(
        "baseline", "m", 1, arm_dir, tmp_path / "out", only=["payload_budget"]
    )
    assert [record["task"] for record in records] == ["payload_budget"]

    with pytest.raises(ValueError, match="arm must be one of"):
        run_arm("candidate", "m", 1, arm_dir, tmp_path / "out")


def test_cli_run_then_report_returns_zero(tmp_path, capsys):
    arm_dir = _arm(tmp_path / "arms", "baseline", BUGGY_SUPPORT)
    out_root = tmp_path / "out"

    exit_code = main(
        [
            "run",
            "--arm",
            "baseline",
            "--model",
            "cli/model",
            "--reps",
            "1",
            "--pythonpath",
            str(arm_dir),
            "--root",
            str(out_root),
            "--only",
            "payload_budget",
        ]
    )
    run_output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert run_output["recorded"] == 1
    assert run_output["run_ids"] == ["payload_budget-r0"]

    assert main(["report", "--models", "cli/model", "--root", str(out_root)]) == 0
