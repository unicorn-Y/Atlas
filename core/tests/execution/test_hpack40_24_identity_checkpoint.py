"""Real probes for the process identity ledger and checkpoint/handoff (HPACK-40).

The ledger, checkpoint files and log files are real on-disk state; the identity
probes run against real live/dead processes owned by this interpreter.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from atlas.execution.process_registry import (
    IdentityLedger,
    ProcessRegistry,
    ProcessState,
    kill_tree,
    restore_from_checkpoint,
)

pytestmark = pytest.mark.unit

SLEEP_CHILD = "import time\ntime.sleep(60)\n"
PROMPT_CHILD = """\
import sys

sys.stdout.write("Password: ")
sys.stdout.flush()
sys.stdin.readline()
"""
TAG_CHILD = """\
import os
import sys

sys.stdout.write(os.environ.get("ATLAS_SPAWN_TAG", ""))
sys.stdout.flush()
"""


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    event = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        event.wait(0.02)
    return predicate()


def write_child(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def test_ledger_proves_live_incarnation_and_pid_reuse(tmp_path: Path) -> None:
    ledger = IdentityLedger(tmp_path / "identity-ledger.json")
    child = subprocess.Popen([sys.executable, "-c", SLEEP_CHILD])
    try:
        create_time = psutil.Process(child.pid).create_time()
        ledger.record_spawn(
            child.pid, create_time, "v1:unit:owner:label:pid:ct", home=str(tmp_path)
        )
        match = ledger.lookup(child.pid)
        assert match.alive is True
        assert match.reused is False
        assert match.create_time == pytest.approx(create_time)
        assert ledger.refuse_writers(str(tmp_path)) is True
        assert ledger.refuse_writers(str(tmp_path / "other-home")) is False

        # A live pid registered with a different birth is a reused number.
        ledger.record_spawn(child.pid, create_time - 5000.0, "forged")
        forged = ledger.lookup(child.pid)
        assert forged.reused is True
        assert forged.alive is False
        assert ledger.refuse_writers(str(tmp_path)) is False
    finally:
        child.kill()
        child.wait(timeout=5)
    after = ledger.lookup(child.pid)
    assert after.alive is False
    assert after.reused is False


def test_spawn_tag_is_stamped_into_the_child_environment(tmp_path: Path) -> None:
    child = write_child(tmp_path, "tag_child.py", TAG_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn(
            [sys.executable, str(child)], cwd=tmp_path, owner="tag-owner", label="tag"
        )
        assert (
            record.wait_for_state({ProcessState.EXITED, ProcessState.FAILED}, timeout=10)
            is ProcessState.EXITED
        )
        printed = registry.read_output(record, 0, 4096).data.decode("utf-8").strip()
        assert printed == record.spawn_tag
        assert printed.startswith("v1:")


def test_env_scope_excludes_secrets_and_keeps_allowlist(tmp_path: Path) -> None:
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path,
            env={"ATLAS_UNIT_FLAG": "1", "ATLAS_UNIT_TOKEN": "do-not-record", "PLAIN_VALUE": "x"},
            label="scope",
        )
        assert record.env_scope.get("ATLAS_UNIT_FLAG") == "1"
        assert "ATLAS_UNIT_TOKEN" not in record.env_scope
        assert "PLAIN_VALUE" not in record.env_scope
        assert registry.terminate_tree(record) is ProcessState.KILLED


def test_kill_tree_refuses_a_recycled_identity(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", SLEEP_CHILD])
    try:
        create_time = psutil.Process(child.pid).create_time()
        assert kill_tree(child.pid, create_time - 500.0) is False
        assert child.poll() is None
        assert child.pid and psutil.Process(child.pid).is_running()
        assert kill_tree(child.pid, create_time) is True
        assert wait_until(lambda: child.poll() is not None, timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_checkpoint_is_cross_process_readable_and_restores_identity(tmp_path: Path) -> None:
    child = write_child(tmp_path, "prompt_child.py", PROMPT_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn(
            [sys.executable, str(child)], cwd=tmp_path, owner="ckpt", label="ckpt"
        )
        assert (
            record.wait_for_state({ProcessState.AWAITING_INPUT}, timeout=5)
            is ProcessState.AWAITING_INPUT
        )
        payload = registry.checkpoint(record)
        path = registry.checkpoints_dir / f"{record.record_id}.json"
        assert path.is_file()
        assert payload["pid"] == record.pid
        assert payload["create_time"] == record.create_time
        assert payload["argv"][1] == str(child)
        assert payload["cwd"] == str(tmp_path)
        assert payload["state"] == ProcessState.AWAITING_INPUT.value
        assert Path(payload["stdout"]["path"]).is_file()

        reader = (
            "import json,sys\n"
            "payload=json.load(open(sys.argv[1],encoding='utf-8'))\n"
            "print(payload['pid'], payload['state'], payload['stdout']['total_bytes'], sep='|')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", reader, str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert completed.returncode == 0, completed.stderr
        pid_text, state_text, total_text = completed.stdout.strip().split("|")
        assert int(pid_text) == record.pid
        assert state_text == ProcessState.AWAITING_INPUT.value
        assert int(total_text) == len(b"Password: ")

        restored = restore_from_checkpoint(path)
        assert restored.detached is True
        assert restored.pid == record.pid
        assert restored.create_time == record.create_time
        assert restored.state is ProcessState.AWAITING_INPUT
        assert restored.stdout_log.total_bytes == len(b"Password: ")

        assert registry.terminate_tree(record) is ProcessState.KILLED
        assert record.survivors == []


def test_restore_reports_lost_for_gone_and_reused_processes(tmp_path: Path) -> None:
    child = write_child(tmp_path, "sleep_child.py", SLEEP_CHILD)
    with ProcessRegistry(tmp_path / "registry") as registry:
        record = registry.spawn([sys.executable, str(child)], cwd=tmp_path, label="lost")
        payload = registry.checkpoint(record)
        path = registry.checkpoints_dir / f"{record.record_id}.json"

        registry.terminate_tree(record)
        gone = restore_from_checkpoint(path)
        assert gone.state is ProcessState.LOST
        assert gone.termination_reason == "process_gone"

        reused_payload = dict(payload)
        # Keep the pid alive but give it a different birth: the kernel number now
        # belongs to this very process, so a restore that adopts it would kill a
        # stranger — it must refuse instead.
        reused_payload["pid"] = os.getpid()
        reused_payload["create_time"] = psutil.Process(os.getpid()).create_time() - 5000.0
        reused_path = registry.checkpoints_dir / "reused.json"
        reused_path.write_text(json.dumps(reused_payload), encoding="utf-8")
        reused = restore_from_checkpoint(reused_path)
        assert reused.state is ProcessState.LOST
        assert reused.termination_reason == "pid_reused"


def test_handoff_adopts_the_same_incarnation_in_a_second_registry(tmp_path: Path) -> None:
    child = write_child(tmp_path, "prompt_child.py", PROMPT_CHILD)
    with (
        ProcessRegistry(tmp_path / "registry-a") as first,
        ProcessRegistry(tmp_path / "registry-b") as second,
    ):
        record = first.spawn(
            [sys.executable, str(child)], cwd=tmp_path, owner="handoff", label="handoff"
        )
        assert (
            record.wait_for_state({ProcessState.AWAITING_INPUT}, timeout=5)
            is ProcessState.AWAITING_INPUT
        )

        handed = first.handoff(record, second)
        assert handed.pid == record.pid
        assert handed.create_time == record.create_time
        assert handed.detached is True
        assert second.get(record.record_id) is handed
        assert record.handed_off_to == str(Path(second.root))
        assert second.read_output(handed, 0, 4096).data == b"Password: "
        assert handed.state is ProcessState.AWAITING_INPUT

        assert second.terminate_tree(handed) is ProcessState.KILLED
        assert handed.survivors == []
        assert wait_until(lambda: not _alive(record.pid), timeout=5)


def test_owner_death_supervisor_bootstrap_compiles() -> None:
    from atlas.execution.process_registry.termination import _SUPERVISOR_CODE

    compile(_SUPERVISOR_CODE, "<owner-death-supervisor>", "exec")


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        return psutil.Process(pid).is_running()
    except (psutil.NoSuchProcess, OSError):
        return False
