"""Parallel JSONL batch runner for Atlas evaluations.

:class:`BatchRunner` reads a dataset through :mod:`atlas.evals.datasets`, splits
it into batches, and executes every sample through an **injected callable**; the
default is a genuine ThreadPoolExecutor-driven echo worker, so a bare CLI run
actually executes code rather than simulating it.  Each sample writes
``trajectories/<sample_id>.jsonl`` and appends one record to ``results.jsonl``;
``checkpoint.json`` is atomically replaced after every completed sample with the
completed identities, their prompt digests, and exact counters.

Resume semantics
----------------
A sample counts as completed when the checkpoint (or a previous ``results.jsonl``
row) records its identity **and** the recorded prompt digest equals the current
prompt's sha256.  Editing a prompt therefore re-runs that sample even when its
``id`` is unchanged; checkpoint recovery also works when only the results log
survived a crash.

Concurrency and interruption
----------------------------
Workers run in a thread pool, one batch at a time.  A worker exception marks
that sample ``failed`` and the batch continues.  A per-sample timeout marks the
sample ``failed`` with ``error="timeout"`` and discards its eventual payload.
A real ``KeyboardInterrupt`` (or any ``BaseException`` escaping a worker)
persists the checkpoint and propagates; calling :meth:`BatchRunner.run` again
with ``resume=True`` picks up exactly the samples that were not completed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

from .datasets import (
    DatasetError,
    Sample,
    append_jsonl,
    load_jsonl,
    prompt_digest,
    sample_digest,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BatchRunner",
    "RunSummary",
    "SampleResult",
    "default_worker",
    "main",
]

#: A worker receives one sample and returns JSON-serializable trajectory data.
Worker = Callable[[Sample], Any]

COMPLETED = "completed"
FAILED = "failed"
SKIPPED = "skipped"


def default_worker(sample: Sample) -> dict[str, Any]:
    """Default worker: a real callable that echoes the prompt.

    The CLI uses it so ``main`` is a functional smoke run; library callers
    inject their own worker (an agent call, a model call, a subprocess driver).
    """
    return {
        "sample_id": sample.sample_id,
        "prompt_digest": sample.content_digest,
        "prompt": sample.prompt,
    }


@dataclass(frozen=True, slots=True)
class SampleResult:
    """Per-sample outcome recorded in the summary and ``results.jsonl``."""

    sample_id: str
    status: str
    prompt_digest: str
    wall_s: float
    output: str | None = None
    error: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "status": self.status,
            "prompt_digest": self.prompt_digest,
            "wall_s": self.wall_s,
            "output": self.output,
            "error": self.error,
        }


@dataclass(slots=True)
class RunSummary:
    """Exact counters for one :meth:`BatchRunner.run` invocation."""

    total: int
    completed: int
    failed: int
    skipped: int
    duration_s: float
    completed_total: int
    results: list[SampleResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "completed": self.completed,
            "failed": self.failed,
            "skipped": self.skipped,
            "completed_total": self.completed_total,
            "duration_s": self.duration_s,
            "samples": [result.to_record() for result in self.results],
        }


class BatchRunner:
    """Run a JSONL dataset in parallel batches with checkpointed resume."""

    def __init__(
        self,
        dataset: str | Path | Sequence[Sample],
        output_dir: str | Path,
        *,
        worker: Worker | None = None,
        batch_size: int = 32,
        workers: int = 4,
        max_samples: int | None = None,
        timeout: float | None = None,
        run_name: str | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")
        if isinstance(dataset, (str, Path)):
            self.dataset_file: Path | None = Path(dataset)
            samples = load_jsonl(dataset)
        else:
            self.dataset_file = None
            samples = list(dataset)
            for sample in samples:
                if not isinstance(sample, Sample):
                    raise DatasetError("in-memory datasets must contain Sample objects")
        if max_samples is not None:
            if max_samples < 1:
                raise ValueError("max_samples must be >= 1")
            samples = samples[:max_samples]
        if not samples:
            raise DatasetError("dataset is empty")
        self.dataset: list[Sample] = samples
        # The dataset is immutable after construction; hashing it on every
        # checkpoint write would make a run quadratic in dataset size.
        self._dataset_digest = sample_digest(samples)
        self.worker: Worker = worker or default_worker
        self.batch_size = batch_size
        self.workers = workers
        self.max_samples = max_samples
        self.timeout = timeout
        self.run_name = run_name or "atlas-eval"
        self.clock = clock
        self.output_dir = Path(output_dir)
        self.trajectories_dir = self.output_dir / "trajectories"
        self.results_file = self.output_dir / "results.jsonl"
        self.checkpoint_file = self.output_dir / "checkpoint.json"
        self._lock = threading.Lock()

    # -- structure -----------------------------------------------------

    @property
    def dataset_digest(self) -> str:
        return self._dataset_digest

    @property
    def batches(self) -> list[list[Sample]]:
        return [
            self.dataset[index : index + self.batch_size]
            for index in range(0, len(self.dataset), self.batch_size)
        ]

    # -- persistence ---------------------------------------------------

    def _load_checkpoint(self) -> dict[str, Any]:
        if not self.checkpoint_file.exists():
            return {}
        try:
            data = json.loads(self.checkpoint_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            logger.warning("unreadable checkpoint %s: %s", self.checkpoint_file, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def _scan_results_log(self) -> dict[str, str]:
        """``sample_id -> prompt_digest`` from results.jsonl, latest row wins.

        A later ``failed`` row removes an earlier completion, so a resumed run
        retries a sample whose most recent attempt failed.
        """
        completed: dict[str, str] = {}
        if not self.results_file.exists():
            return completed
        for line in self.results_file.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            sample_id = record.get("sample_id")
            digest = record.get("prompt_digest")
            if not isinstance(sample_id, str) or not isinstance(digest, str):
                continue
            if record.get("status") == COMPLETED:
                completed[sample_id] = digest
            elif record.get("status") == FAILED:
                completed.pop(sample_id, None)
        return completed

    def _completed_identities(self) -> dict[str, str]:
        """Merge checkpoint and results-log completion maps (checkpoint wins)."""
        completed = self._scan_results_log()
        checkpoint = self._load_checkpoint()
        stored = checkpoint.get("completed")
        if isinstance(stored, dict):
            for sample_id, digest in stored.items():
                if isinstance(sample_id, str) and isinstance(digest, str):
                    completed[sample_id] = digest
        return completed

    def _write_checkpoint(
        self,
        completed: dict[str, str],
        *,
        total: int,
        run_completed: int,
        run_failed: int,
        skipped: int,
        started_at: float,
    ) -> None:
        payload = {
            "run_name": self.run_name,
            "dataset_digest": self.dataset_digest,
            "completed": dict(sorted(completed.items())),
            "completed_ids": sorted(completed),
            "stats": {
                "total": total,
                "completed": run_completed,
                "failed": run_failed,
                "skipped": skipped,
                "completed_total": len(completed),
                "duration_s": round(self.clock() - started_at, 3),
            },
            "last_updated": datetime.now().isoformat(timespec="seconds"),
        }
        atomic_write_text(
            self.checkpoint_file,
            json.dumps(payload, ensure_ascii=False, indent=2),
            create_parents=True,
        )

    def _trajectory_path(self, sample_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in sample_id)[:80]
        if safe != sample_id:
            # Distinct ids that sanitize identically must not overwrite each
            # other's trajectory file.
            safe = f"{safe or 'sample'}-{prompt_digest(sample_id)[:8]}"
        return self.trajectories_dir / f"{safe}.jsonl"

    def _write_trajectory(self, sample: Sample, payload: Any) -> Path:
        path = self._trajectory_path(sample.sample_id)
        items = payload if isinstance(payload, list) else [payload]
        lines: list[str] = []
        for item in items:
            lines.append(json.dumps(item, ensure_ascii=False, default=str))
        atomic_write_text(path, "".join(line + "\n" for line in lines), create_parents=True)
        return path

    # -- execution -----------------------------------------------------

    def _record(
        self,
        result: SampleResult,
        completed: dict[str, str],
        counters: dict[str, int],
        skipped: int,
        started_at: float,
    ) -> None:
        with self._lock:
            append_jsonl(self.results_file, [result.to_record()], validate=False)
            if result.status == COMPLETED:
                completed[result.sample_id] = result.prompt_digest
                counters["completed"] += 1
            elif result.status == FAILED:
                counters["failed"] += 1
            self._write_checkpoint(
                completed,
                total=len(self.dataset),
                run_completed=counters["completed"],
                run_failed=counters["failed"],
                skipped=skipped,
                started_at=started_at,
            )

    def _run_one(self, sample: Sample) -> SampleResult:
        started = self.clock()
        try:
            payload = self.worker(sample)
        except Exception as exc:  # noqa: BLE001 — a failing sample must not abort the batch
            logger.warning("sample %s failed: %s", sample.sample_id, exc)
            return SampleResult(
                sample_id=sample.sample_id,
                status=FAILED,
                prompt_digest=sample.content_digest,
                wall_s=round(self.clock() - started, 4),
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            output = self._write_trajectory(sample, payload)
        except Exception as exc:  # noqa: BLE001 — disk error keeps the batch alive, recorded as failed
            logger.warning("sample %s trajectory write failed: %s", sample.sample_id, exc)
            return SampleResult(
                sample_id=sample.sample_id,
                status=FAILED,
                prompt_digest=sample.content_digest,
                wall_s=round(self.clock() - started, 4),
                error=f"trajectory_write: {type(exc).__name__}: {exc}",
            )
        return SampleResult(
            sample_id=sample.sample_id,
            status=COMPLETED,
            prompt_digest=sample.content_digest,
            wall_s=round(self.clock() - started, 4),
            output=str(output),
        )

    def run(self, *, resume: bool = False) -> RunSummary:
        """Execute pending samples; with ``resume`` skip already-completed ones."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.trajectories_dir.mkdir(parents=True, exist_ok=True)
        started_at = self.clock()
        completed: dict[str, str] = {}
        if resume:
            current = {
                sample.sample_id: sample.content_digest for sample in self.dataset
            }
            completed = {
                sample_id: digest
                for sample_id, digest in self._completed_identities().items()
                if current.get(sample_id) == digest
            }
        results: list[SampleResult] = []
        skipped = 0
        pending: list[Sample] = []
        for sample in self.dataset:
            if resume and completed.get(sample.sample_id) == sample.content_digest:
                skipped += 1
                results.append(
                    SampleResult(
                        sample_id=sample.sample_id,
                        status=SKIPPED,
                        prompt_digest=sample.content_digest,
                        wall_s=0.0,
                        output=str(self._trajectory_path(sample.sample_id)),
                    )
                )
            else:
                pending.append(sample)

        counters = {"completed": 0, "failed": 0}
        self._write_checkpoint(
            completed,
            total=len(self.dataset),
            run_completed=0,
            run_failed=0,
            skipped=skipped,
            started_at=started_at,
        )
        timed_out = False
        executor = ThreadPoolExecutor(
            max_workers=self.workers, thread_name_prefix="atlas-eval"
        )
        try:
            for batch in _chunk(pending, self.batch_size):
                submitted: list[tuple[Future[SampleResult], Sample, float]] = [
                    (executor.submit(self._run_one, sample), sample, self.clock())
                    for sample in batch
                ]
                for future, sample, submitted_at in submitted:
                    if self.timeout is None:
                        timeout = None
                    else:
                        timeout = max(0.0, self.timeout - (self.clock() - submitted_at))
                    try:
                        result = future.result(timeout=timeout)
                    except TimeoutError:
                        timed_out = True
                        logger.warning(
                            "sample %s timed out after %.1fs",
                            sample.sample_id,
                            self.timeout or 0.0,
                        )
                        result = SampleResult(
                            sample_id=sample.sample_id,
                            status=FAILED,
                            prompt_digest=sample.content_digest,
                            wall_s=round(self.clock() - submitted_at, 4),
                            error="timeout",
                        )
                    results.append(result)
                    self._record(result, completed, counters, skipped, started_at)
        except BaseException:
            # KeyboardInterrupt / SystemExit: persist what finished, leave the
            # rest uncompleted so a resume run retries exactly those samples.
            self._write_checkpoint(
                completed,
                total=len(self.dataset),
                run_completed=counters["completed"],
                run_failed=counters["failed"],
                skipped=skipped,
                started_at=started_at,
            )
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=not timed_out, cancel_futures=True)

        duration = self.clock() - started_at
        self._write_checkpoint(
            completed,
            total=len(self.dataset),
            run_completed=counters["completed"],
            run_failed=counters["failed"],
            skipped=skipped,
            started_at=started_at,
        )
        return RunSummary(
            total=len(self.dataset),
            completed=counters["completed"],
            failed=counters["failed"],
            skipped=skipped,
            duration_s=round(duration, 3),
            completed_total=len(completed),
            results=results,
        )


def _chunk(items: Sequence[Sample], size: int) -> Iterable[list[Sample]]:
    for index in range(0, len(items), size):
        yield list(items[index : index + size])


def _resolve_worker(spec: str) -> Worker:
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise ValueError("--worker must look like 'package.module:function'")
    module = importlib.import_module(module_name)
    worker = getattr(module, attribute)
    if not callable(worker):
        raise ValueError(f"worker {spec!r} is not callable")
    return worker


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns a process exit code (0 on a completed run)."""
    parser = argparse.ArgumentParser(description="Run an Atlas JSONL evaluation batch.")
    parser.add_argument("--dataset", required=True, help="input JSONL dataset")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-samples", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None, help="per-sample seconds")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--run-name", default=None)
    parser.add_argument(
        "--worker",
        default=None,
        help="'package.module:function' callable; defaults to the echo worker",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        worker = _resolve_worker(args.worker) if args.worker else None
        runner = BatchRunner(
            args.dataset,
            args.out,
            worker=worker,
            batch_size=args.batch_size,
            workers=args.workers,
            max_samples=args.max_samples,
            timeout=args.timeout,
            run_name=args.run_name,
        )
        summary = runner.run(resume=args.resume)
    except (DatasetError, FileNotFoundError, ValueError, OSError, ImportError) as exc:
        logger.error("batch run failed to start: %s", exc)
        return 2
    except KeyboardInterrupt:
        logger.error("interrupted; checkpoint kept for --resume")
        return 130
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
