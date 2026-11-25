"""HPACK-61: termination signals unwind the stack, with a real Windows console probe.

The decisive check starts a real child interpreter group and delivers a real
``CTRL_BREAK_EVENT`` (Windows) or ``SIGTERM`` (POSIX); the child's ``finally`` must run and
its exit status must be signal-style. Handlers are never mocked.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from atlas.runtime.termination_guard import TERMINATION_SIGNALS, unwind_on_termination

pytestmark = pytest.mark.unit

CORE_ROOT = Path(__file__).resolve().parents[2]

CHILD_SCRIPT = """
import sys
import time
from pathlib import Path

from atlas.runtime.termination_guard import unwind_on_termination

marker = Path(sys.argv[1])
print("ready", flush=True)
with unwind_on_termination():
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        marker.write_text("cleaned", encoding="utf-8")
"""


@pytest.fixture(autouse=True)
def _restore_signal_handlers():
    saved = {signum: signal.getsignal(signum) for signum in TERMINATION_SIGNALS}
    for signum in TERMINATION_SIGNALS:
        signal.signal(signum, signal.SIG_DFL)
    yield
    for signum, handler in saved.items():
        try:
            signal.signal(signum, handler)
        except (OSError, ValueError, RuntimeError):
            pass


def test_termination_signals_cover_the_platform():
    assert signal.SIGTERM in TERMINATION_SIGNALS
    if sys.platform == "win32":
        assert signal.SIGBREAK in TERMINATION_SIGNALS
        assert not hasattr(signal, "SIGHUP")
    else:
        assert signal.SIGHUP in TERMINATION_SIGNALS


def test_guard_installs_a_handler_and_restores_it():
    previous = signal.getsignal(signal.SIGTERM)
    with unwind_on_termination():
        assert signal.getsignal(signal.SIGTERM) != previous
        assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) == previous


def test_custom_handler_is_respected_inside_and_outside_the_guard():
    def custom(signum, frame):  # noqa: ARG001 - signal handler signature
        raise RuntimeError("caller-owned shutdown")

    signal.signal(signal.SIGTERM, custom)
    with unwind_on_termination():
        assert signal.getsignal(signal.SIGTERM) is custom
    assert signal.getsignal(signal.SIGTERM) is custom


def test_worker_thread_leaves_process_handlers_alone():
    observed: list[object] = []

    def worker() -> None:
        before = signal.getsignal(signal.SIGTERM)
        with unwind_on_termination():
            observed.append(signal.getsignal(signal.SIGTERM))
        observed.append(before)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert observed == [signal.SIG_DFL, signal.SIG_DFL]


def test_nested_guard_does_not_stack_a_second_handler():
    with unwind_on_termination():
        installed = signal.getsignal(signal.SIGTERM)
        with unwind_on_termination():
            assert signal.getsignal(signal.SIGTERM) is installed
        assert signal.getsignal(signal.SIGTERM) is installed
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def test_signal_raises_systemexit_and_runs_finally():
    cleaned: list[str] = []
    with pytest.raises(SystemExit) as raised:
        with unwind_on_termination():
            try:
                signal.raise_signal(signal.SIGTERM)
            finally:
                cleaned.append("finally")
    assert raised.value.code == 128 + signal.SIGTERM
    assert cleaned == ["finally"]
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def _start_child(tmp_path: Path) -> tuple[subprocess.Popen, Path]:
    script = tmp_path / "signal_child.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    marker = tmp_path / "cleanup.marker"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CORE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [sys.executable, str(script), str(marker)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        creationflags=creationflags,
    )
    holder: list[str] = []
    ready = threading.Event()

    def read_ready() -> None:
        line = process.stdout.readline() if process.stdout else ""
        if line:
            holder.append(line)
            ready.set()

    threading.Thread(target=read_ready, daemon=True).start()
    if not ready.wait(20):
        process.kill()
        pytest.fail(f"child never became ready: {process.stderr.read() if process.stderr else ''}")
    assert holder and holder[0].strip() == "ready"
    return process, marker


@pytest.mark.skipif(sys.platform != "win32", reason="CTRL_BREAK_EVENT is Windows-only")
def test_real_ctrl_break_unwinds_the_child(tmp_path):
    process, marker = _start_child(tmp_path)
    try:
        os.kill(process.pid, signal.CTRL_BREAK_EVENT)
        returncode = process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    assert returncode == 128 + signal.SIGBREAK == 149
    assert marker.read_text(encoding="utf-8") == "cleaned"
    stderr = process.stderr.read() if process.stderr else ""
    assert "Traceback" not in stderr, stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM path")
def test_real_sigterm_unwinds_the_child(tmp_path):
    process, marker = _start_child(tmp_path)
    try:
        process.send_signal(signal.SIGTERM)
        returncode = process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    assert returncode == 128 + signal.SIGTERM
    assert marker.read_text(encoding="utf-8") == "cleaned"
