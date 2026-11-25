"""Real-process probes for the background process registry (HPACK-40).

Every test here starts a real interpreter, reads its real output files, and
verifies the process tree is gone with psutil.  No mocks.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from atlas.execution.process_registry import (
    AwaitingInputDetector,
    ProcessRegistry,
    ProcessState,
)

pytestmark = pytest.mark.unit

PROMPT_CHILD = """\
import sys

sys.stdout.write("Password: ")
sys.stdout.flush()
sys.stderr.write("starting up\\n")
sys.stderr.flush()
line = sys.stdin.readline()
sys.stdout.write("got:" + line.strip() + "\\n")
sys.stdout.flush()
"""

TREE_CHILD = """\
import subprocess
import sys
import time

time.sleep(0.25)  # let the registry assign this process to its job first
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
sys.stdout.write("grandchild:%d\\n" % grandchild.pid)
sys.stdout.flush()
time.sleep(60)
"""

BULK_CHILD = """\
import sys

for index in range(400):
    sys.stdout.write("line-%04d-" % index + "x" * 40 + "\\n")
sys.stdout.write("TAIL-MARKER\\n")
sys.stdout.flush()
"""


def wait_until(predicate, timeout: float = 5.0) -> bool:
    """Bounded wait using an event wait (never ``time.sleep`` polling)."""
    deadline = time.monotonic() + timeout
    event = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        event.wait(0.02)
    return predicate()


def pid_alive(pid: int) -> bool:
    try:
        process = psutil.Process(int(pid))
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False


def write_child(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def test_awaiting_input_log_readback_and_tree_termination(tmp_path: Path) -> None:
    child = write_child(tmp_path, "prompt_child.py", PROMPT_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn(
            [sys.executable, str(child)],
            cwd=tmp_path,
            owner="unit",
            label="prompt",
        )
        state = record.wait_for_state({ProcessState.AWAITING_INPUT}, timeout=5)
        assert state is ProcessState.AWAITING_INPUT, record.state
        assert record.pid and record.create_time is not None
        assert record.last_prompt is not None and "Password:" in record.last_prompt

        assert wait_until(
            lambda: registry.read_output(record, 0, 4096, stream="stderr").data.endswith(b"\n"),
            timeout=5,
        )
        stdout_path = Path(record.stdout_log.path)
        stderr_path = Path(record.stderr_log.path)
        assert stdout_path.is_file() and stderr_path.is_file()
        assert stdout_path.parent == stderr_path.parent
        assert stdout_path.name != stderr_path.name

        first = registry.read_output(record.id, 0, 4096)
        assert first.data == b"Password: "
        assert first.next_offset == len(b"Password: ")
        assert first.total_bytes == len(b"Password: ")
        second = registry.read_output(record.pid, first.next_offset, 4096)
        assert second.data == b""
        assert second.eof is True
        stderr_chunk = registry.read_output(record, 0, 4096, stream="stderr")
        assert b"starting up" in stderr_chunk.data

        assert record.state in {ProcessState.AWAITING_INPUT, ProcessState.RUNNING}
        assert registry.terminate_tree(record) is ProcessState.KILLED
        assert record.survivors == []
        assert pid_alive(record.pid) is False
        assert record.termination_reason == "terminate_tree"


def test_terminate_tree_kills_grandchildren_without_orphans(tmp_path: Path) -> None:
    child = write_child(tmp_path, "tree_child.py", TREE_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn([sys.executable, str(child)], cwd=tmp_path, label="tree")
        if os.name == "nt":
            # The tree is contained by a real kill-on-close Job Object, not by the
            # psutil fallback: the probe would silently weaken otherwise.
            assert record.job is not None
        assert wait_until(
            lambda: b"grandchild:" in registry.read_output(record.id, 0, 4096).data,
            timeout=5,
        )
        output = registry.read_output(record.id, 0, 4096).data.decode("ascii", "replace")
        grandchild = int(output.split("grandchild:", 1)[1].splitlines()[0])
        assert pid_alive(grandchild) is True

        assert registry.terminate_tree(record) is ProcessState.KILLED
        assert record.survivors == []
        assert pid_alive(record.pid) is False
        assert pid_alive(grandchild) is False


def test_exit_and_failure_states_are_distinct(tmp_path: Path) -> None:
    with ProcessRegistry(tmp_path / "registry") as registry:
        good = registry.spawn(
            [sys.executable, "-c", "print('done', flush=True)"],
            cwd=tmp_path,
            label="ok",
        )
        assert (
            good.wait_for_state({ProcessState.EXITED, ProcessState.FAILED}, timeout=10)
            is ProcessState.EXITED
        )
        assert good.exit_code == 0

        bad = registry.spawn(
            [sys.executable, "-c", "raise SystemExit(3)"],
            cwd=tmp_path,
            label="bad",
        )
        assert (
            bad.wait_for_state({ProcessState.EXITED, ProcessState.FAILED}, timeout=10)
            is ProcessState.FAILED
        )
        assert bad.exit_code == 3
        assert registry.read_output(good, 0, 64).data == b"done\r\n"


def test_output_log_is_bounded_and_offsets_stay_monotonic(tmp_path: Path) -> None:
    child = write_child(tmp_path, "bulk_child.py", BULK_CHILD)
    with ProcessRegistry(tmp_path / "registry", max_log_bytes=2048) as registry:
        record = registry.spawn([sys.executable, str(child)], cwd=tmp_path, label="bulk")
        assert (
            record.wait_for_state({ProcessState.EXITED, ProcessState.FAILED}, timeout=15)
            is ProcessState.EXITED
        )
        log = record.stdout_log
        assert log.total_bytes > 2048
        assert log.dropped_prefix > 0
        assert Path(log.path).stat().st_size <= 2048
        assert Path(log.path).stat().st_size == log.total_bytes - log.dropped_prefix
        tail = registry.read_output(record, log.total_bytes - 24, 64)
        assert b"TAIL-MARKER" in tail.data
        clamped = registry.read_output(record, 0, 16)
        assert clamped.dropped_prefix == log.dropped_prefix
        assert clamped.offset == 0


def test_spawn_failure_produces_failed_record(tmp_path: Path) -> None:
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn([str(tmp_path / "does-not-exist.exe")], label="missing")
        assert record.state is ProcessState.FAILED
        assert record.error
        assert record.pid is None


ANSI_PROMPT_CHILD = (
    "import sys\n"
    "esc = chr(27)\n"
    "sys.stdout.write(esc + '[1m' + 'Password:' + esc + '[0m ' + ' ')\n"
    "sys.stdout.flush()\n"
    "sys.stdin.readline()\n"
)


def test_ansi_wrapped_prompt_is_detected_but_log_keeps_raw_bytes(tmp_path: Path) -> None:
    child = write_child(tmp_path, "ansi_prompt.py", ANSI_PROMPT_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn([sys.executable, str(child)], cwd=tmp_path, label="ansi")
        state = record.wait_for_state({ProcessState.AWAITING_INPUT}, timeout=5)
        assert state is ProcessState.AWAITING_INPUT
        raw = registry.read_output(record, 0, 4096).data
        assert b"\x1b[1m" in raw and b"Password:" in raw
        assert record.last_prompt is not None and "Password:" in record.last_prompt
        assert "\x1b" not in record.last_prompt
        assert registry.terminate_tree(record) is ProcessState.KILLED


def test_prompt_patterns_are_recognized_after_ansi_stripping() -> None:
    prompts = (
        "[y/N]",
        "(yes/no)",
        "Password:",
        "Press any key to continue",
        "Continue?",
        ">>> ",
        "Select an option",
    )
    for prompt in prompts:
        detector = AwaitingInputDetector()
        matched = detector.scan_tail("\x1b[32mbanner\x1b[0m\n" + prompt + " ")
        assert matched is not None, prompt
    detector = AwaitingInputDetector()
    assert detector.scan_tail("ordinary output without a question\n") is None
