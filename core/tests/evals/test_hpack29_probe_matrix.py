"""HPACK-29 probe matrix: fresh interpreter, temp HOME, exit+marker judgement."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from atlas.evals.probe_matrix import (
    Probe,
    format_table,
    main,
    run_matrix,
    run_probe,
)

pytestmark = pytest.mark.unit

_ENV_PROBE = '''\
import json
import os
import sys

print(json.dumps({
    "home": os.environ.get("HOME"),
    "userprofile": os.environ.get("USERPROFILE"),
    "data": os.environ.get("ATLAS_DATA_DIR"),
    "data_is_dir": os.path.isdir(os.environ.get("ATLAS_DATA_DIR", "")),
    "home_is_dir": os.path.isdir(os.environ.get("HOME", "")),
    "pythonpath": os.environ.get("PYTHONPATH"),
    "cwd": os.getcwd(),
    "argv1": sys.argv[1] if len(sys.argv) > 1 else "",
}))
print("ENV_OK")
'''


def test_probe_runs_in_fresh_interpreter_with_temp_home(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    probe = Probe(
        source=True,
        script=_ENV_PROBE,
        marker="ENV_OK",
        name="env_probe",
        args=("{repo}",),
    )

    result = run_probe(probe, repo)

    assert result.passed is True, result.output
    assert result.returncode == 0
    payload = json.loads(next(line for line in result.output.splitlines() if line.startswith("{")))
    assert payload["pythonpath"] == str(repo.resolve())
    assert payload["cwd"] == str(repo.resolve())
    assert payload["argv1"] == str(repo.resolve())
    assert payload["home"] != os.environ.get("HOME")
    assert payload["home"] == payload["userprofile"]
    assert payload["home_is_dir"] is True
    assert payload["data_is_dir"] is True
    assert "atlas-probe-" in payload["home"]


def test_both_exit_code_and_marker_gate_pass(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    passing = Probe(source=True, script='print("MARKER_OK")\n', marker="MARKER_OK")
    wrong_marker = Probe(source=True, script='print("OTHER")\n', marker="MARKER_OK")
    nonzero = Probe(
        source=True,
        script='print("MARKER_OK")\nraise SystemExit(3)\n',
        marker="MARKER_OK",
    )

    assert run_probe(passing, repo).passed is True
    missing = run_probe(wrong_marker, repo)
    assert missing.passed is False
    assert missing.returncode == 0
    failing = run_probe(nonzero, repo)
    assert failing.passed is False
    assert failing.returncode == 3


def test_live_probes_only_run_with_live_flag(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    probe = Probe(
        source=True,
        script='print("LIVE_OK")\n',
        marker="LIVE_OK",
        live=True,
        name="live_demo",
    )

    assert run_matrix(repo, probes=[probe]) == []
    rows = run_matrix(repo, live=True, probes=[probe])
    assert len(rows) == 1
    assert rows[0].results[0].passed is True


def test_timeout_terminates_probe(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    probe = Probe(
        source=True,
        script='import time\nprint("START")\ntime.sleep(10)\nprint("NEVER")\n',
        marker="NEVER",
        timeout=0.2,
        name="slow_probe",
    )

    started = time.perf_counter()
    result = run_probe(probe, repo)
    elapsed = time.perf_counter() - started

    assert result.timed_out is True
    assert result.returncode == 124
    assert result.passed is False
    assert elapsed < 5


def test_compare_two_repos_and_only_filter(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    probe = Probe(
        source=True,
        script='print("COLUMN_OK")\n',
        marker="COLUMN_OK",
        name="column_probe",
    )

    rows = run_matrix(first, compare=second, probes=[probe], only="column")

    assert len(rows) == 1
    assert [result.repo for result in rows[0].results] == [
        str(first.resolve()),
        str(second.resolve()),
    ]
    assert all(result.passed for result in rows[0].results)
    assert run_matrix(first, probes=[probe], only="no-such-probe") == []
    table = format_table(rows, [str(first), str(second)])
    assert "first" in table and "second" in table and "PASS" in table


def test_missing_script_is_reported_without_crashing(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()

    result = run_probe(Probe(script="evals/does_not_exist.py"), repo)

    assert result.passed is False
    assert result.returncode == 127
    assert "probe script not found" in result.output


def test_main_runs_builtin_probes_against_this_checkout(tmp_path, capsys):
    core_root = Path(__file__).resolve().parents[2]
    assert (core_root / "atlas" / "evals" / "datasets.py").is_file()

    exit_code = main(["--repo", str(core_root)])
    output = capsys.readouterr().out

    assert exit_code == 0, output
    assert output.count("PASS") == 2
    assert "eval_package_import" in output
    assert "dataset_jsonl_roundtrip" in output
    assert "live_gate" not in output
