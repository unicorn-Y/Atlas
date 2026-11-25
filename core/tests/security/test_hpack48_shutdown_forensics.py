"""HPACK-48: shutdown forensics from real process exits (subprocess probes).

Two child Python processes exercise the two exits that matter:

* a **normal exit** — ``atexit`` runs, the dump is written atomically, and the
  pending-cleanup list names exactly the action that never completed;
* ``os._exit`` — ``atexit`` is skipped entirely (the child's atexit directory
  stays empty), and only the shutdown watchdog's dump records the death.

The parent reads both dumps back with the same reader production uses, so the
artifact format is verified end to end rather than in memory.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.runtime.lifecycle_watchdog import (
    ShutdownForensics,
    latest_shutdown_forensics,
    read_shutdown_forensics,
    write_forensics_dump,
)

pytestmark = pytest.mark.unit

CORE_DIR = Path(__file__).resolve().parents[2]


def _run_script(script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in a real child interpreter bound to this checkout."""
    env = {**os.environ, "PYTHONPATH": str(CORE_DIR)}
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=str(CORE_DIR),
        env=env,
        timeout=180,
    )


def test_normal_exit_writes_atexit_forensics_with_pending_cleanup(tmp_path):
    dump_dir = tmp_path / "forensics"
    script = f"""
import os
from atlas.runtime.lifecycle_watchdog import ShutdownForensics

forensics = ShutdownForensics(directory={str(dump_dir)!r}, max_files=3)
pending = forensics.register_cleanup("flush-output-buffers")
forensics.complete_cleanup(forensics.register_cleanup("already-finished"))
forensics.install()
print("READY", os.getpid(), flush=True)
"""
    completed = _run_script(script)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("READY")
    child_pid = int(completed.stdout.split()[1])

    files = sorted(dump_dir.glob("shutdown-forensics-*.json"))
    assert len(files) == 1, list(dump_dir.iterdir())
    payload = read_shutdown_forensics(files[0])
    assert payload is not None
    assert payload["schema_version"] == 1
    assert payload["pid"] == child_pid
    assert payload["reason"] == "atexit"
    assert payload["pending_cleanups"] == ["flush-output-buffers"]
    assert any(row["name"] == "MainThread" for row in payload["threads"])
    stacks = "\n".join(row["stack"] for row in payload["threads"])
    assert "_handle_exit" in stacks or "atexit" in stacks
    assert payload["faulthandler"]
    assert "Current thread" in payload["faulthandler"] or "Thread" in payload["faulthandler"]
    assert not list(dump_dir.glob("*.tmp"))
    assert latest_shutdown_forensics(dump_dir) == files[0]
    assert read_shutdown_forensics(files[0]) == payload


def test_os_exit_skips_atexit_and_only_the_watchdog_records_it(tmp_path):
    atexit_dir = tmp_path / "atexit-dir"
    dump = tmp_path / "watchdog" / "shutdown-dump.json"
    script = f"""
import os, time
from atlas.runtime.lifecycle_watchdog import ShutdownForensics, install_shutdown_watchdog

forensics = ShutdownForensics(directory={str(atexit_dir)!r}, max_files=2)
token = forensics.register_cleanup("drain-output-queue")
forensics.install()
install_shutdown_watchdog(0.05, {str(dump)!r}, pending_supplier=lambda: (token,))
time.sleep(0.5)
os._exit(0)
"""
    completed = _run_script(script)
    assert completed.returncode == 0, completed.stderr

    payload = read_shutdown_forensics(dump)
    assert payload is not None, "the watchdog wrote no dump before os._exit"
    assert payload["reason"] == "shutdown-timeout"
    assert payload["pending_cleanups"] == ["drain-output-queue#1"]
    assert payload["extra"]["grace_seconds"] == 0.05
    assert payload["threads"]
    assert payload["faulthandler"]
    assert not list(dump.parent.glob("*.tmp"))

    # os._exit bypasses atexit: the ShutdownForensics directory stayed empty.
    assert not list(atexit_dir.glob("shutdown-forensics-*.json"))


def test_forensics_rotation_keeps_newest_and_is_atomic(tmp_path):
    forensics = ShutdownForensics(directory=tmp_path, max_files=2)
    written = [forensics.snapshot(f"unit-{index}") for index in range(5)]
    assert all(path is not None for path in written)

    files = sorted(tmp_path.glob("shutdown-forensics-*.json"))
    assert len(files) == 2
    assert files[-1] == written[-1]
    assert latest_shutdown_forensics(tmp_path) == written[-1]
    assert not list(tmp_path.glob("*.tmp"))

    payload = read_shutdown_forensics(written[-1])
    assert payload["reason"] == "unit-4"
    assert payload["pending_cleanups"] == []


def test_read_shutdown_forensics_rejects_missing_and_non_object_files(tmp_path):
    assert read_shutdown_forensics(tmp_path / "absent.json") is None
    array_file = tmp_path / "array.json"
    array_file.write_text("[1, 2, 3]", encoding="utf-8")
    assert read_shutdown_forensics(array_file) is None
    garbage_file = tmp_path / "garbage.json"
    garbage_file.write_text("{not json", encoding="utf-8")
    assert read_shutdown_forensics(garbage_file) is None
    assert latest_shutdown_forensics(tmp_path / "empty-dir") is None


def test_write_forensics_dump_is_readable_and_leaves_no_temp(tmp_path):
    target = tmp_path / "direct" / "dump.json"
    written = write_forensics_dump(
        target, reason="manual", extra={"answer": 42}, pending_cleanups=["cleanup-a"]
    )
    assert written == target
    payload = read_shutdown_forensics(target)
    assert payload is not None
    assert payload["reason"] == "manual"
    assert payload["extra"] == {"answer": 42}
    assert payload["pending_cleanups"] == ["cleanup-a"]
    assert payload["pid"] == os.getpid()
    assert not list(target.parent.glob("*.tmp"))
    assert json.dumps(payload)  # the dump is JSON-serializable


def test_forensics_signal_handlers_install_and_restore(tmp_path):
    forensics = ShutdownForensics(directory=tmp_path, max_files=1)
    signum = int(signal.SIGTERM)
    original = signal.getsignal(signum)
    try:
        forensics.install(signals=True)
        assert signal.getsignal(signum) != original
    finally:
        forensics.uninstall()
    assert signal.getsignal(signum) == original
