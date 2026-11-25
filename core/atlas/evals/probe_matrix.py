"""Probe matrix: run standalone scripts in fresh interpreters against checkouts.

Each :class:`Probe` is a script plus an expected stdout marker.  A probe
"passes" when its process exits 0 **and** stdout contains the marker; the marker
is the observable behavior a fix is supposed to guarantee, so the assertion
lives in the probe rather than in this runner.

Isolation per probe: a brand-new interpreter (``-s`` so user site-packages are
not consulted but ``PYTHONPATH`` still works), a throwaway ``HOME`` /
``USERPROFILE`` / ``ATLAS_DATA_DIR``, ``PYTHONPATH=<repo>`` and ``cwd=<repo>``.
Probe scripts may be external files or inline source staged into the throwaway
directory, so adding a probe never requires shipping extra files.

Probes marked ``live`` (real provider spend in deployments) are skipped unless
``live=True`` / ``--live`` is passed.  The built-in live probe only checks the
``ATLAS_LIVE=1`` gate; deployments register their own spending probes through
the ``probes=`` argument.  Nothing here performs network I/O by itself.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = [
    "PROBES",
    "MatrixRow",
    "Probe",
    "ProbeResult",
    "format_table",
    "main",
    "run_matrix",
    "run_probe",
]

DEFAULT_TIMEOUT = 240.0
#: Environment variables that must never leak into a probe's fresh HOME.
_CREDENTIAL_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIALS")


@dataclass(frozen=True, slots=True)
class Probe:
    """One standalone probe.

    ``script`` is either a path relative to the checkout (or absolute) or, when
    ``source`` is true, the Python source itself, staged into the temporary
    probe directory.  ``args`` may contain ``{repo}`` placeholders.
    """

    script: str
    args: tuple[str, ...] = ()
    marker: str = ""
    live: bool = False
    timeout: float = DEFAULT_TIMEOUT
    name: str = ""
    source: bool = False
    note: str = ""

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        if self.source:
            return "inline_probe"
        return Path(self.script).stem or "probe"


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Outcome of one probe against one checkout."""

    repo: str
    probe: str
    passed: bool
    returncode: int
    duration_s: float
    output: str
    timed_out: bool = False

    def cell(self) -> str:
        if self.timed_out:
            return "TIMEOUT"
        return "PASS" if self.passed else f"FAIL(rc={self.returncode})"


@dataclass(frozen=True, slots=True)
class MatrixRow:
    """One probe evaluated against every checkout in the matrix."""

    probe: Probe
    results: tuple[ProbeResult, ...]


_IMPORT_SOURCE = '''\
import atlas.evals.batch_runner as batch_runner
import atlas.evals.datasets as datasets

assert callable(datasets.load_jsonl)
assert callable(datasets.write_jsonl)
assert callable(batch_runner.BatchRunner)
print("ATLAS_EVAL_IMPORT_OK")
'''

_JSONL_SOURCE = '''\
import os
from pathlib import Path

from atlas.evals.datasets import load_jsonl, sample_digest, write_jsonl

root = Path(os.environ["ATLAS_DATA_DIR"]) / "probe"
root.mkdir(parents=True, exist_ok=True)
path = root / "samples.jsonl"
write_jsonl(path, [{"id": "a", "prompt": "hello"}, {"prompt": "world"}])
samples = load_jsonl(path)
assert len(samples) == 2, samples
assert sample_digest(samples) == sample_digest(load_jsonl(path))
print("ATLAS_EVAL_JSONL_OK")
'''

_LIVE_SOURCE = '''\
import os

if os.environ.get("ATLAS_LIVE") != "1":
    raise SystemExit("ATLAS_LIVE=1 is required for live probes")
print("ATLAS_LIVE_READY")
'''

#: Built-in probes; all are offline.  ``live`` here is a gate demonstration.
PROBES: tuple[Probe, ...] = (
    Probe(
        source=True,
        script=_IMPORT_SOURCE,
        marker="ATLAS_EVAL_IMPORT_OK",
        name="eval_package_import",
        note="atlas.evals imports cleanly under PYTHONPATH",
    ),
    Probe(
        source=True,
        script=_JSONL_SOURCE,
        marker="ATLAS_EVAL_JSONL_OK",
        name="dataset_jsonl_roundtrip",
        note="real JSONL write/read under a throwaway ATLAS_DATA_DIR",
    ),
    Probe(
        source=True,
        script=_LIVE_SOURCE,
        marker="ATLAS_LIVE_READY",
        live=True,
        name="live_gate",
        note="runs only with --live and ATLAS_LIVE=1",
    ),
)


def _probe_env(root: Path, repo: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.upper().endswith(_CREDENTIAL_SUFFIXES):
            env.pop(key, None)
    home = root / "home"
    data = root / "data"
    home.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["ATLAS_DATA_DIR"] = str(data)
    env["PYTHONPATH"] = str(repo)
    return env


def run_probe(
    probe: Probe,
    repo: str | Path,
    *,
    interpreter: str | None = None,
    timeout: float | None = None,
    env_overrides: dict[str, str] | None = None,
) -> ProbeResult:
    """Run one probe in a fresh interpreter against ``repo`` (the import root)."""
    repo_path = Path(repo).resolve()
    effective_timeout = timeout if timeout is not None else probe.timeout
    root = Path(tempfile.mkdtemp(prefix="atlas-probe-"))
    started = time.perf_counter()
    output = ""
    returncode = 127
    timed_out = False
    try:
        if probe.source:
            script_path = root / f"{probe.display_name}.py"
            script_path.write_text(probe.script, encoding="utf-8")
        else:
            candidate = Path(probe.script)
            script_path = candidate if candidate.is_absolute() else repo_path / candidate
        if not script_path.exists():
            output = f"probe script not found: {script_path}"
            return ProbeResult(
                repo=str(repo_path),
                probe=probe.display_name,
                passed=False,
                returncode=returncode,
                duration_s=round(time.perf_counter() - started, 4),
                output=output,
            )
        env = _probe_env(root, repo_path)
        if env_overrides:
            env.update(env_overrides)
        command = [
            interpreter or sys.executable,
            "-s",
            str(script_path),
            *[argument.format(repo=str(repo_path)) for argument in probe.args],
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=str(repo_path),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                check=False,
            )
            returncode = completed.returncode
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = 124
            stdout = _stream(exc.stdout)
            stderr = _stream(exc.stderr)
        except OSError as exc:
            returncode = 126
            stdout = ""
            stderr = f"cannot start interpreter: {type(exc).__name__}: {exc}"
        output = (stdout + "\n" + stderr).strip()
        passed = (not timed_out) and returncode == 0 and (
            probe.marker in stdout if probe.marker else True
        )
        return ProbeResult(
            repo=str(repo_path),
            probe=probe.display_name,
            passed=passed,
            returncode=returncode,
            duration_s=round(time.perf_counter() - started, 4),
            output=output,
            timed_out=timed_out,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _stream(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _select(probes: Sequence[Probe] | None, live: bool, only: str | None) -> list[Probe]:
    selected: list[Probe] = []
    for probe in probes if probes is not None else PROBES:
        if probe.live and not live:
            continue
        if (
            only
            and only not in probe.display_name
            and only not in probe.script
            and only not in probe.note
        ):
            continue
        selected.append(probe)
    return selected


def run_matrix(
    repo: str | Path,
    compare: str | Path | None = None,
    live: bool = False,
    only: str | None = None,
    *,
    probes: Sequence[Probe] | None = None,
    interpreter: str | None = None,
    timeout: float | None = None,
) -> list[MatrixRow]:
    """Run the selected probes against one checkout (optionally comparing two)."""
    repos = [Path(repo).resolve()]
    if compare:
        repos.append(Path(compare).resolve())
    rows: list[MatrixRow] = []
    for probe in _select(probes, live, only):
        cells = tuple(
            run_probe(probe, target, interpreter=interpreter, timeout=timeout)
            for target in repos
        )
        rows.append(MatrixRow(probe=probe, results=cells))
    return rows


def format_table(rows: Sequence[MatrixRow], repos: Sequence[str]) -> str:
    """Render the matrix as a text table (one column per checkout)."""
    if not rows:
        return "(no probes selected)"
    width = max(len(row.probe.display_name) for row in rows)
    width = max(width, 5)
    headers = [Path(repo).name or str(repo) for repo in repos]
    lines = [
        f"{'probe':<{width}} " + " ".join(f"{header:<14}" for header in headers)
    ]
    lines.append("-" * (width + 1 + 15 * len(headers)))
    for row in rows:
        lines.append(
            f"{row.probe.display_name:<{width}} "
            + " ".join(f"{cell.cell():<14}" for cell in row.results)
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 1 when a gating column has a failure."""
    parser = argparse.ArgumentParser(description="Run the Atlas probe matrix.")
    parser.add_argument("--repo", required=True, help="checkout / import root to probe")
    parser.add_argument("--compare", default=None, help="second checkout for side-by-side columns")
    parser.add_argument("--live", action="store_true", help="also run live (spending) probes")
    parser.add_argument("--only", default=None, help="substring filter on name/script/note")
    parser.add_argument("--timeout", type=float, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    repos = [Path(args.repo).resolve()]
    if args.compare:
        repos.append(Path(args.compare).resolve())
    try:
        rows = run_matrix(
            args.repo,
            compare=args.compare,
            live=args.live,
            only=args.only,
            timeout=args.timeout,
        )
    except (OSError, ValueError) as exc:
        logger.error("probe matrix failed: %s", exc)
        return 2
    print(format_table(rows, [str(repo) for repo in repos]))
    if not rows:
        return 0
    # With a comparison column only the candidate (last) column gates, matching
    # the contract that the baseline may legitimately fail a new probe.
    gate = len(repos) - 1
    failed = any(not row.results[gate].passed for row in rows)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
