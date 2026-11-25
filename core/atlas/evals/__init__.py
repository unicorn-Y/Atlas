"""Atlas-native evaluation tooling (HPACK-29 / E-16).

This package is Atlas's own evaluation surface: a resume-safe JSONL batch
runner, a two-arm A/B harness whose only variable is ``PYTHONPATH``, a probe
matrix that judges standalone scripts by exit code plus stdout marker, a
codebase-navigability benchmark, and the dataset primitives all three share.

Design rules:

* every entry point is a pure(ish) function or injectable callable — CLI and
  tests use the same code path, and no worker/model is hard-wired;
* resume is content-addressed (sample identity + prompt digest), never line
  index;
* probes assert in the probe (exit + marker); the runner only schedules them;
* all artifacts are local files; nothing in this package performs network I/O
  on import or during a normal unit run.

Importing the package only binds names; it does not touch operator state,
start processes, or load a tokenizer.
"""

from __future__ import annotations

from .ab_eval import (
    ARMS,
    TASKS,
    Task,
    default_task_runner,
    read_trace,
    report,
    run_arm,
    run_task,
)
from .batch_runner import BatchRunner, RunSummary, SampleResult, default_worker
from .datasets import (
    DatasetError,
    Sample,
    append_jsonl,
    load_jsonl,
    prompt_digest,
    sample_digest,
    write_jsonl,
)
from .navigability import bench
from .probe_matrix import (
    PROBES,
    MatrixRow,
    Probe,
    ProbeResult,
    run_matrix,
    run_probe,
)

__all__ = [
    "ARMS",
    "PROBES",
    "TASKS",
    "BatchRunner",
    "DatasetError",
    "MatrixRow",
    "Probe",
    "ProbeResult",
    "RunSummary",
    "Sample",
    "SampleResult",
    "Task",
    "append_jsonl",
    "bench",
    "default_task_runner",
    "default_worker",
    "load_jsonl",
    "prompt_digest",
    "read_trace",
    "report",
    "run_arm",
    "run_matrix",
    "run_probe",
    "run_task",
    "sample_digest",
    "write_jsonl",
]
