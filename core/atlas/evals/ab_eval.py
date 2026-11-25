"""Two-arm A/B evaluation where the only controlled variable is ``PYTHONPATH``.

Atlas port of the tool-performance AB harness contract:

* Two arms, ``baseline`` and ``fixes``.  Both run the same tasks from the same
  interpreter with the same environment; **only** ``PYTHONPATH`` differs, so a
  measured delta is attributable to the checkout under test.
* Every task is a real, runnable driver script staged into a temporary
  workspace.  The default task runner launches ``sys.executable`` as a real
  subprocess and reads a trace JSON written by the driver containing
  ``llm_calls``, ``tool_calls``, ``tool_errors``, ``retry_after_error``,
  ``tool_bytes``, ``wall_s`` and ``success``.
* Results append to ``<out_root>/results/<model>/<arm>/meta.jsonl`` and are
  deduplicated by ``run_id``, so re-invoking an arm resumes instead of
  re-running completed tasks.
* :func:`report` compares the arms per task and in total.

The shipped task set expects a module named ``abeval_support`` on the arm's
``PYTHONPATH`` exposing ``resolve_value()``, ``fetch(key)`` and
``build_payload()``.  That is intentional: the harness measures the arm's
implementation, and the module is the thing a fix changes.  Deployments add
their own :class:`Task` objects; nothing here performs network calls.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .datasets import append_jsonl

logger = logging.getLogger(__name__)

__all__ = [
    "ARMS",
    "Task",
    "TASKS",
    "default_task_runner",
    "main",
    "normalize_trace",
    "read_trace",
    "report",
    "run_arm",
    "run_task",
]

ARMS: tuple[str, str] = ("baseline", "fixes")
TRACE_FIELDS: tuple[str, ...] = (
    "llm_calls",
    "tool_calls",
    "tool_errors",
    "retry_after_error",
    "tool_bytes",
)
DEFAULT_TIMEOUT = 120.0


@dataclass(frozen=True, slots=True)
class Task:
    """One runnable evaluation task.

    ``source`` is the full driver script (written to the workspace as
    ``driver.py``); it receives the trace path as ``sys.argv[1]``.  ``marker``
    is a stdout substring that must appear on success.
    """

    name: str
    source: str
    marker: str
    description: str = ""


_TASK_RESOLVE = '''\
import json
import sys

trace = {
    "llm_calls": 1,
    "tool_calls": 0,
    "tool_errors": 0,
    "retry_after_error": 0,
    "tool_bytes": 0,
    "success": False,
}
try:
    import abeval_support as support
    trace["tool_calls"] = 1
    value = support.resolve_value()
    trace["tool_bytes"] = len(str(value).encode("utf-8"))
    trace["success"] = value == "OK_4419"
except Exception as exc:
    trace["tool_errors"] = 1
    print("TASK_ERROR resolve_value:", type(exc).__name__, exc)
if trace["success"]:
    print("TASK_OK resolve_value")
elif trace["tool_errors"] == 0:
    print("TASK_BAD resolve_value")
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(trace, handle)
sys.exit(0 if trace["success"] else 1)
'''

_TASK_RETRY = '''\
import json
import sys

trace = {
    "llm_calls": 0,
    "tool_calls": 0,
    "tool_errors": 0,
    "retry_after_error": 0,
    "tool_bytes": 0,
    "success": False,
}
last_failed = False
for attempt in range(3):
    trace["llm_calls"] += 1
    trace["tool_calls"] += 1
    if last_failed:
        trace["retry_after_error"] += 1
    try:
        import abeval_support as support
        payload = support.fetch("records")
        trace["tool_bytes"] += len(json.dumps(payload, sort_keys=True).encode("utf-8"))
        if payload.get("value") == "OK_FETCH":
            trace["success"] = True
            print("TASK_OK retry_after_error")
            break
        raise ValueError("unexpected payload")
    except Exception as exc:
        trace["tool_errors"] += 1
        last_failed = True
        print("TASK_RETRY retry_after_error:", attempt, type(exc).__name__, exc)
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(trace, handle)
sys.exit(0 if trace["success"] else 1)
'''

_TASK_PAYLOAD = '''\
import json
import sys

trace = {
    "llm_calls": 1,
    "tool_calls": 0,
    "tool_errors": 0,
    "retry_after_error": 0,
    "tool_bytes": 0,
    "success": False,
}
try:
    import abeval_support as support
    trace["tool_calls"] = 1
    payload = support.build_payload()
    encoded = json.dumps(payload, sort_keys=True)
    trace["tool_bytes"] = len(encoded.encode("utf-8"))
    trace["success"] = payload.get("status") == "OK_BYTES"
except Exception as exc:
    trace["tool_errors"] = 1
    print("TASK_ERROR payload_budget:", type(exc).__name__, exc)
if trace["success"]:
    print("TASK_OK payload_budget")
elif trace["tool_errors"] == 0:
    print("TASK_BAD payload_budget")
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(trace, handle)
sys.exit(0 if trace["success"] else 1)
'''

TASKS: dict[str, Task] = {
    "resolve_value": Task(
        name="resolve_value",
        source=_TASK_RESOLVE,
        marker="TASK_OK resolve_value",
        description="resolve a support-module value; buggy arms raise",
    ),
    "retry_after_error": Task(
        name="retry_after_error",
        source=_TASK_RETRY,
        marker="TASK_OK retry_after_error",
        description="retry a failing tool call; a fix succeeds on the first try",
    ),
    "payload_budget": Task(
        name="payload_budget",
        source=_TASK_PAYLOAD,
        marker="TASK_OK payload_budget",
        description="measure tool-result bytes fed back to the model",
    ),
}

#: ``task_runner(task, workspace, pythonpath, timeout)`` -> run-result mapping.
TaskRunner = Callable[[Task, Path, str, float], Mapping[str, Any]]


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def normalize_trace(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize a trace mapping to the seven scored fields with defaults."""
    data = raw if isinstance(raw, Mapping) else {}
    trace: dict[str, Any] = {name: _as_int(data.get(name, 0)) for name in TRACE_FIELDS}
    trace["wall_s"] = round(_as_float(data.get("wall_s", 0.0)), 4)
    trace["success"] = bool(data.get("success", False))
    return trace


def read_trace(path: str | Path) -> dict[str, Any]:
    """Read a trace file as a JSON object or a JSONL stream of partial updates.

    A JSONL trace accumulates numeric counters and takes the last ``success``
    value, which mirrors how streaming observability sinks flush events.
    Missing or unparsable files score as all-zero, not as an exception.
    """
    path = Path(path)
    if not path.exists():
        return normalize_trace({})
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    stripped = text.strip()
    if not stripped:
        return normalize_trace({})
    try:
        parsed = json.loads(stripped)
    except ValueError:
        pass
    else:
        return normalize_trace(parsed if isinstance(parsed, Mapping) else {})

    totals: dict[str, Any] = {name: 0 for name in TRACE_FIELDS}
    totals["success"] = False
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, Mapping):
            continue
        for name in TRACE_FIELDS:
            totals[name] += _as_int(event.get(name, 0))
        if "wall_s" in event:
            totals["wall_s"] = _as_float(event.get("wall_s"))
        if "success" in event:
            totals["success"] = bool(event.get("success"))
    return normalize_trace(totals)


def default_task_runner(
    task: Task, workspace: Path, pythonpath: str, timeout: float = DEFAULT_TIMEOUT
) -> Mapping[str, Any]:
    """Run ``task`` in a real child interpreter with ``PYTHONPATH=pythonpath``.

    The workspace is the only thing written; the environment is copied verbatim
    except for ``PYTHONPATH``, which is exactly the A/B variable.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    driver = workspace / "driver.py"
    driver.write_text(task.source, encoding="utf-8")
    trace_path = workspace / "trace.json"
    if trace_path.exists():
        trace_path.unlink()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(pythonpath)
    started = time.perf_counter()
    timed_out = False
    stdout = ""
    stderr = ""
    try:
        completed = subprocess.run(
            [sys.executable, str(driver), str(trace_path)],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        exit_code = completed.returncode
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = _decode_timeout_stream(exc.stdout)
        stderr = _decode_timeout_stream(exc.stderr)
    wall_s = round(time.perf_counter() - started, 4)
    combined = (stdout + "\n" + stderr).strip()
    trace = read_trace(trace_path)
    if timed_out:
        trace = dict(trace, success=False, wall_s=wall_s)
    return {
        "trace": trace,
        "trace_path": str(trace_path),
        "exit": exit_code,
        "timed_out": timed_out,
        "stdout": stdout,
        "tail": "\n".join(combined.splitlines()[-12:]),
        "wall_s": wall_s,
        # A missing trace plus no output plus a non-zero exit means the child
        # never started executing the driver (bad interpreter/PYTHONPATH crash).
        "infra_crash": (not trace_path.exists()) and not combined and exit_code != 0,
    }


def _decode_timeout_stream(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _run_id(task_name: str, rep: int) -> str:
    return f"{task_name}-r{rep}"


def _model_slug(model: str) -> str:
    return model.replace("/", "_").replace(":", "_").replace("\\", "_")


def _meta_path(out_root: Path, model: str, arm: str) -> Path:
    return out_root / "results" / _model_slug(model) / arm / "meta.jsonl"


def _read_meta(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def run_task(
    task: Task,
    *,
    arm: str,
    model: str,
    rep: int,
    pythonpath: str | Path,
    workspace: Path,
    task_runner: TaskRunner | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Execute one task through the runner and normalize it into a meta record."""
    runner = task_runner or default_task_runner
    run_id = _run_id(task.name, rep)
    started = time.perf_counter()
    try:
        raw = runner(task, workspace, str(pythonpath), timeout)
    except Exception as exc:  # noqa: BLE001 — an injected runner must not abort the arm
        raw = {
            "trace": {"success": False, "wall_s": round(time.perf_counter() - started, 4)},
            "exit": -1,
            "tail": f"runner_error: {type(exc).__name__}: {exc}",
            "stdout": "",
            "timed_out": False,
            "infra_crash": False,
            "wall_s": round(time.perf_counter() - started, 4),
        }
        logger.warning("task %s runner error: %s", run_id, exc)

    if not isinstance(raw, Mapping):
        raw = {
            "trace": {"success": False},
            "exit": -1,
            "tail": f"runner returned {type(raw).__name__}, expected a mapping",
            "stdout": "",
            "timed_out": False,
            "infra_crash": False,
            "wall_s": round(time.perf_counter() - started, 4),
        }

    trace_raw = raw.get("trace") if isinstance(raw, Mapping) else None
    trace = normalize_trace(trace_raw if isinstance(trace_raw, Mapping) else raw)
    wall_s = _as_float(raw.get("wall_s", trace.get("wall_s", 0.0)))
    output = str(raw.get("stdout") or raw.get("tail") or "")
    exit_code = _as_int(raw.get("exit", 0))
    marker_ok = not task.marker or task.marker in output
    success = bool(trace["success"]) and exit_code == 0 and marker_ok
    record = {
        "run_id": run_id,
        "task": task.name,
        "rep": rep,
        "arm": arm,
        "model": model,
        "pythonpath": str(pythonpath),
        "exit": exit_code,
        "wall_s": round(wall_s, 4),
        "success": success,
        **{name: trace[name] for name in TRACE_FIELDS},
        "tail": str(raw.get("tail") or ""),
        "infra_crash": bool(raw.get("infra_crash", False)),
        "timed_out": bool(raw.get("timed_out", False)),
    }
    return record


def run_arm(
    arm: str,
    model: str,
    reps: int,
    pythonpath: str | Path,
    out_root: str | Path,
    task_runner: TaskRunner | None = None,
    *,
    tasks: Mapping[str, Task] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    only: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Run every selected task ``reps`` times for one arm; append to meta.jsonl.

    Completed ``run_id`` values already present in the meta log are skipped, so
    re-running after an interruption resumes.  Returns the records appended in
    this invocation.
    """
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {arm!r}")
    if reps < 0:
        raise ValueError("reps must be >= 0")
    out_root = Path(out_root)
    pythonpath = Path(pythonpath)
    task_set = tasks or TASKS
    selected = [
        task for task in task_set.values() if not only or task.name in set(only)
    ]
    meta_path = _meta_path(out_root, model, arm)
    done = {record.get("run_id") for record in _read_meta(meta_path)}
    appended: list[dict[str, Any]] = []
    for rep in range(reps):
        for task in selected:
            run_id = _run_id(task.name, rep)
            if run_id in done:
                continue
            workspace = out_root / "runs" / _model_slug(model) / arm / run_id
            workspace.mkdir(parents=True, exist_ok=True)
            record = run_task(
                task,
                arm=arm,
                model=model,
                rep=rep,
                pythonpath=pythonpath,
                workspace=workspace,
                task_runner=task_runner,
                timeout=timeout,
            )
            if record["infra_crash"]:
                logger.warning(
                    "[%s/%s] %s INFRA-CRASH exit=%s — not recorded, resume will retry",
                    arm,
                    model,
                    run_id,
                    record["exit"],
                )
                continue
            append_jsonl(meta_path, [record], validate=False)
            done.add(run_id)
            appended.append(record)
    return appended


def _mean(rows: Sequence[Mapping[str, Any]], field: str) -> float:
    if not rows:
        return 0.0
    return round(sum(_as_float(row.get(field, 0.0)) for row in rows) / len(rows), 3)


def _aggregate(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "n": len(rows),
        "success_rate": round(
            sum(1 for row in rows if row.get("success")) / len(rows), 4
        )
        if rows
        else 0.0,
        "llm_calls": _mean(rows, "llm_calls"),
        "tool_calls": _mean(rows, "tool_calls"),
        "tool_errors": _mean(rows, "tool_errors"),
        "retry_after_error": _mean(rows, "retry_after_error"),
        "tool_bytes": _mean(rows, "tool_bytes"),
        "wall_s": _mean(rows, "wall_s"),
    }


_DELTA_FIELDS = (
    "success_rate",
    "llm_calls",
    "tool_calls",
    "tool_errors",
    "retry_after_error",
    "tool_bytes",
    "wall_s",
)


def _delta(baseline: Mapping[str, Any], fixes: Mapping[str, Any]) -> dict[str, float]:
    return {
        field: round(_as_float(fixes.get(field, 0.0)) - _as_float(baseline.get(field, 0.0)), 4)
        for field in _DELTA_FIELDS
    }


def _resolve_root(out_root: str | Path | None) -> Path:
    if out_root is not None:
        return Path(out_root)
    return Path(os.environ.get("ATLAS_EVAL_ROOT", "atlas-eval-workspace"))


def report(
    models: Sequence[str],
    *,
    out_root: str | Path | None = None,
    tasks: Mapping[str, Task] | None = None,
) -> dict[str, Any]:
    """Aggregate both arms per task and print the delta (fixes - baseline)."""
    root = _resolve_root(out_root)
    task_set = tasks or TASKS
    result: dict[str, Any] = {"models": {}}
    for model in models:
        per_task: dict[str, dict[str, list[dict[str, Any]]]] = {}
        deduped: dict[str, dict[str, dict[str, Any]]] = {}
        for arm in ARMS:
            records = _read_meta(_meta_path(root, model, arm))
            # Later rows win: a resume never rewrites a run_id, but a manual
            # rerun appends, and the most recent measurement is the truth.
            deduped[arm] = {
                record["run_id"]: record
                for record in records
                if isinstance(record.get("run_id"), str)
            }
        all_ids = sorted(set(deduped[ARMS[0]]) | set(deduped[ARMS[1]]))
        for run_id in all_ids:
            for arm in ARMS:
                record = deduped[arm].get(run_id)
                if record is None:
                    continue
                per_task.setdefault(str(record.get("task")), {}).setdefault(arm, []).append(record)
        task_reports: dict[str, Any] = {}
        totals: dict[str, list[dict[str, Any]]] = {arm: [] for arm in ARMS}
        print(f"\n================ MODEL: {model} ================")
        header = (
            f"{'task':20s} | {'arm':8s} | {'n':>2s} {'ok%':>4s} {'llm':>5s} "
            f"{'tool':>5s} {'errs':>5s} {'retr':>5s} {'kb':>6s} {'wall':>6s}"
        )
        print(header)
        print("-" * len(header))
        ordered_tasks = list(task_set) + sorted(
            name for name in per_task if name not in task_set
        )
        for task_name in ordered_tasks:
            arms_here = per_task.get(task_name, {})
            task_reports[task_name] = {}
            for arm in ARMS:
                rows = arms_here.get(arm, [])
                if not rows:
                    continue
                totals[arm].extend(rows)
                aggregate = _aggregate(rows)
                task_reports[task_name][arm] = aggregate
                print(
                    f"{task_name:20s} | {arm:8s} | {aggregate['n']:2d} "
                    f"{aggregate['success_rate'] * 100:3.0f}% "
                    f"{aggregate['llm_calls']:5.1f} {aggregate['tool_calls']:5.1f} "
                    f"{aggregate['tool_errors']:5.1f} {aggregate['retry_after_error']:5.1f} "
                    f"{aggregate['tool_bytes'] / 1024:6.0f} {aggregate['wall_s']:5.0f}s"
                )
        print("-" * len(header))
        total_reports: dict[str, Any] = {}
        for arm in ARMS:
            aggregate = _aggregate(totals[arm])
            if not aggregate["n"]:
                continue
            total_reports[arm] = aggregate
            print(
                f"{'TOTAL':20s} | {arm:8s} | {aggregate['n']:2d} "
                f"{aggregate['success_rate'] * 100:3.0f}% "
                f"{aggregate['llm_calls']:5.1f} {aggregate['tool_calls']:5.1f} "
                f"{aggregate['tool_errors']:5.1f} {aggregate['retry_after_error']:5.1f} "
                f"{aggregate['tool_bytes'] / 1024:6.0f} {aggregate['wall_s']:5.0f}s"
            )
        delta = (
            _delta(total_reports[ARMS[0]], total_reports[ARMS[1]])
            if all(arm in total_reports for arm in ARMS)
            else {}
        )
        if delta:
            print(f"DELTA (fixes - baseline): {json.dumps(delta, sort_keys=True)}")
        result["models"][model] = {
            "tasks": task_reports,
            "totals": total_reports,
            "delta": delta,
        }
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: ``run`` one arm or ``report`` both arms."""
    parser = argparse.ArgumentParser(description="Two-arm Atlas evaluation (PYTHONPATH isolation).")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="run one arm")
    run_parser.add_argument("--arm", choices=ARMS, required=True)
    run_parser.add_argument("--model", required=True)
    run_parser.add_argument("--reps", type=int, required=True)
    run_parser.add_argument("--pythonpath", required=True)
    run_parser.add_argument("--root", default=None, help="results/workspace root")
    run_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    run_parser.add_argument("--only", default=None, help="comma-separated task names")
    report_parser = subparsers.add_parser("report", help="compare arms")
    report_parser.add_argument("--models", required=True, help="comma-separated model ids")
    report_parser.add_argument("--root", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "run":
        only = args.only.split(",") if args.only else None
        try:
            appended = run_arm(
                args.arm,
                args.model,
                args.reps,
                args.pythonpath,
                _resolve_root(args.root),
                timeout=args.timeout,
                only=only,
            )
        except (ValueError, OSError) as exc:
            logger.error("AB run failed to start: %s", exc)
            return 2
        print(
            json.dumps(
                {
                    "arm": args.arm,
                    "model": args.model,
                    "recorded": len(appended),
                    "run_ids": [record["run_id"] for record in appended],
                },
                indent=2,
            )
        )
        return 0
    report(args.models.split(","), out_root=args.root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
