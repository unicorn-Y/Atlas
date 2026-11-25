"""HPACK-29 batch runner: real threads, real interruption, real resume."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from atlas.evals.batch_runner import BatchRunner, main
from atlas.evals.datasets import Sample

pytestmark = pytest.mark.unit


def _write_dataset(path: Path, count: int) -> Path:
    lines = [json.dumps({"id": f"s{index}", "prompt": f"prompt {index}"}) for index in range(count)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def test_real_thread_pool_run_writes_all_artifacts(tmp_path):
    dataset = _write_dataset(tmp_path / "dataset.jsonl", 5)
    output = tmp_path / "run"
    threads: set[str] = set()
    guard = threading.Lock()

    def worker(sample: Sample) -> dict:
        with guard:
            threads.add(threading.current_thread().name)
        return {"sample_id": sample.sample_id, "echo": sample.prompt}

    runner = BatchRunner(dataset, output, worker=worker, batch_size=2, workers=3)
    summary = runner.run()

    assert (summary.total, summary.completed, summary.failed, summary.skipped) == (5, 5, 0, 0)
    assert summary.completed_total == 5
    assert summary.duration_s >= 0
    assert threads and all(name.startswith("atlas-eval") for name in threads)

    trajectory_files = sorted(path.name for path in (output / "trajectories").glob("*.jsonl"))
    assert trajectory_files == [f"s{index}.jsonl" for index in range(5)]
    for index in range(5):
        row = json.loads(
            (output / "trajectories" / f"s{index}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()[0]
        )
        assert row == {"sample_id": f"s{index}", "echo": f"prompt {index}"}

    results = _jsonl(output / "results.jsonl")
    assert [row["status"] for row in results] == ["completed"] * 5
    assert [row["sample_id"] for row in results] == [f"s{index}" for index in range(5)]

    checkpoint = json.loads((output / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["completed_ids"] == [f"s{index}" for index in range(5)]
    assert checkpoint["stats"]["total"] == 5
    assert checkpoint["stats"]["completed_total"] == 5


def test_failing_worker_isolated_as_failed_sample(tmp_path):
    dataset = _write_dataset(tmp_path / "dataset.jsonl", 4)
    output = tmp_path / "run"

    def worker(sample: Sample) -> dict:
        if sample.sample_id == "s2":
            raise ValueError("simulated tool crash")
        return {"sample_id": sample.sample_id}

    summary = BatchRunner(dataset, output, worker=worker, batch_size=2, workers=2).run()

    assert (summary.completed, summary.failed, summary.skipped) == (3, 1, 0)
    failed = [row for row in _jsonl(output / "results.jsonl") if row["status"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["sample_id"] == "s2"
    assert "ValueError: simulated tool crash" in failed[0]["error"]
    assert (output / "trajectories" / "s2.jsonl").exists() is False
    assert len(list((output / "trajectories").glob("*.jsonl"))) == 3


def test_keyboard_interrupt_keeps_checkpoint_and_resume_finishes(tmp_path):
    dataset = _write_dataset(tmp_path / "dataset.jsonl", 4)
    output = tmp_path / "run"

    def interrupting(sample: Sample) -> dict:
        if sample.sample_id == "s1":
            raise KeyboardInterrupt("simulated ctrl-c")
        return {"sample_id": sample.sample_id}

    interrupted = BatchRunner(
        dataset, output, worker=interrupting, batch_size=1, workers=1
    )
    with pytest.raises(KeyboardInterrupt):
        interrupted.run()

    checkpoint = json.loads((output / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["completed_ids"] == ["s0"]
    assert checkpoint["stats"]["completed"] == 1
    assert checkpoint["stats"]["completed_total"] == 1
    recorded = [row["sample_id"] for row in _jsonl(output / "results.jsonl")]
    assert recorded == ["s0"]

    def steady(sample: Sample) -> dict:
        return {"sample_id": sample.sample_id, "resumed": True}

    summary = BatchRunner(
        dataset, output, worker=steady, batch_size=2, workers=2
    ).run(resume=True)

    assert (summary.total, summary.completed, summary.failed, summary.skipped) == (4, 3, 0, 1)
    assert summary.completed_total == 4
    assert [result.status for result in summary.results].count("skipped") == 1
    resumed_ids = {row["sample_id"] for row in _jsonl(output / "results.jsonl")}
    assert resumed_ids == {"s0", "s1", "s2", "s3"}
    assert (output / "trajectories" / "s1.jsonl").exists()


def test_per_sample_timeout_fails_one_sample_and_continues(tmp_path):
    dataset = _write_dataset(tmp_path / "dataset.jsonl", 2)
    output = tmp_path / "run"

    def worker(sample: Sample) -> dict:
        if sample.sample_id == "s0":
            time.sleep(0.3)
            return {"sample_id": "s0", "late": True}
        return {"sample_id": sample.sample_id}

    summary = BatchRunner(
        dataset, output, worker=worker, batch_size=2, workers=2, timeout=0.05
    ).run()

    assert (summary.completed, summary.failed) == (1, 1)
    failed = [row for row in _jsonl(output / "results.jsonl") if row["status"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["error"] == "timeout"
    assert (output / "trajectories" / "s1.jsonl").exists()


def test_max_samples_truncates_and_cli_main_runs_real_worker(tmp_path, capsys):
    dataset = _write_dataset(tmp_path / "dataset.jsonl", 5)
    output = tmp_path / "cli-run"

    exit_code = main(
        [
            "--dataset",
            str(dataset),
            "--out",
            str(output),
            "--max-samples",
            "2",
            "--batch-size",
            "1",
            "--workers",
            "1",
            "--run-name",
            "cli-smoke",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    summary = json.loads(captured.out)
    assert (summary["total"], summary["completed"], summary["failed"]) == (2, 2, 0)
    assert summary["completed_total"] == 2
    assert (output / "checkpoint.json").exists()
    assert len(list((output / "trajectories").glob("*.jsonl"))) == 2


def test_edited_prompt_under_same_id_is_reprocessed(tmp_path):
    output = tmp_path / "run"
    first = BatchRunner(
        [Sample("stable", "original prompt")], output, worker=lambda sample: {"v": 1}
    )
    assert first.run().completed == 1

    edited = BatchRunner(
        [Sample("stable", "edited prompt")], output, worker=lambda sample: {"v": 2}
    )
    summary = edited.run(resume=True)

    assert (summary.completed, summary.skipped) == (1, 0)
    trajectory = json.loads(
        (output / "trajectories" / "stable.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert trajectory == {"v": 2}
