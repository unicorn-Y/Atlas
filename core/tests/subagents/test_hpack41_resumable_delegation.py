"""HPACK-41: real resumable delegation (file store, subprocess interruption/resume).

Every probe here uses the real filesystem, the real cross-process lock and a
real child interpreter: the first run writes progress and exits 3; a second
:class:`ResumableDelegator` (a fresh instance over the same store file) resumes
from ``--resume`` and completes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from atlas.subagents.output_schema import schema_digest
from atlas.subagents.resumable_delegation import (
    AUTO_AT,
    AUTO_ON_BOOT,
    HANDOFF,
    ON_FIX,
    REPAIR_THEN_CONTINUE,
    DelegationOutcome,
    DelegationRunError,
    ResumableDelegator,
    ResumableLockError,
    ResumableStore,
    ResumableStoreError,
    classify,
    promise,
    record_next_attempt,
)

pytestmark = pytest.mark.unit

CORE_ROOT = Path(__file__).resolve().parents[2]

_PROGRESS_SCRIPT = r'''
import argparse
import json
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--state", required=True)
parser.add_argument("--resume", action="store_true")
args = parser.parse_args()
path = Path(args.state)
if args.resume:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["items"]
    if items != [1, 2, 3]:
        print("unexpected progress: %r" % (items,), file=sys.stderr)
        sys.exit(4)
    items.append(4)
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    print(json.dumps({"resumed": True, "items": items}))
    sys.exit(0)
path.write_text(json.dumps({"items": [1, 2, 3]}), encoding="utf-8")
print(json.dumps({"resumed": False, "items": [1, 2, 3]}))
sys.exit(3)
'''

_LOCK_SCRIPT = r'''
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from atlas.subagents.resumable_delegation import ResumableStore

store = ResumableStore(path=Path(sys.argv[2]), lock_timeout_s=5)
with store.locked():
    print("locked", flush=True)
    time.sleep(0.6)
'''


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    return path


def _subprocess_runner(script: Path, state: Path):
    def runner(request: dict) -> dict:
        command = [sys.executable, str(script), "--state", str(state)]
        if request.get("resume"):
            command.append("--resume")
        completed = subprocess.run(
            command,
            cwd=request.get("cwd") or str(state.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"子进程退出码 {completed.returncode}: "
                f"{completed.stdout}{completed.stderr}"
            )
        return json.loads(completed.stdout)

    return runner


def test_real_subprocess_interrupts_then_resumes_across_new_instances(
    tmp_path: Path,
) -> None:
    script = _write_script(tmp_path, "child_task.py", _PROGRESS_SCRIPT)
    state = tmp_path / "progress.json"
    store_path = tmp_path / "delegation" / "resumable.json"
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array"}},
        "required": ["items"],
    }
    first = ResumableDelegator(
        ResumableStore(path=store_path),
        _subprocess_runner(script, state),
        max_attempts=3,
        ttl_hours=48,
    )
    record = first.start(
        goal="把 4 件事做完",
        context="阶段一",
        backend="subprocess",
        cwd=str(tmp_path),
        output_schema=schema,
        checkpoint={"state_file": str(state)},
    )

    assert record["status"] == "resumable"
    assert record["attempts"] == 1
    assert record["pinned"] is True
    assert record["resume_mode"] == ON_FIX
    assert record["output_schema_digest"] == schema_digest(schema)
    assert record["last_error"] and "3" in record["last_error"]
    assert json.loads(state.read_text(encoding="utf-8"))["items"] == [1, 2, 3]
    # The record really reached disk in the documented document shape.
    persisted = json.loads(store_path.read_text(encoding="utf-8"))
    assert persisted["version"] == 1
    assert persisted["records"][record["subtask_id"]]["status"] == "resumable"
    assert not list(store_path.parent.glob("*.tmp"))

    # A different store + delegator instance over the same file: a restart.
    second_store = ResumableStore(path=store_path)
    second = ResumableDelegator(
        second_store, _subprocess_runner(script, state), max_attempts=3
    )
    resumed = second.resume(record["subtask_id"])

    assert resumed["status"] == "completed"
    assert resumed["attempts"] == 2
    assert resumed["pinned"] is False
    assert resumed["result"] == {"resumed": True, "items": [1, 2, 3, 4]}
    assert json.loads(state.read_text(encoding="utf-8"))["items"] == [1, 2, 3, 4]
    assert second_store.get(record["subtask_id"])["status"] == "completed"


def test_auto_resume_on_boot_resumes_an_interrupted_record(tmp_path: Path) -> None:
    calls: list[int] = []

    def runner(request: dict) -> dict:
        calls.append(request["attempt"])
        if len(calls) == 1:
            raise InterruptedError("模拟进程重启")
        return {"resumed": True, "attempt": request["attempt"]}

    store = ResumableStore(path=tmp_path / "resumable.json")
    delegator = ResumableDelegator(store, runner, max_attempts=3)
    record = delegator.start("重启后继续")
    sid = record["subtask_id"]

    assert record["status"] == "interrupted"
    assert record["resume_mode"] == AUTO_ON_BOOT
    assert record["pinned"] is True
    assert "自动续跑" in promise(record)
    assert "重启" in promise(record)
    assert "进程重启后" in record_next_attempt(record)

    outcome = delegator.auto_resume()
    assert outcome["attempted"] == [sid]
    assert outcome["resumed"] == [sid]
    assert outcome["failed"] == []
    final = store.get(sid)
    assert final["status"] == "completed"
    assert final["attempts"] == 2
    assert final["result"] == {"resumed": True, "attempt": 2}
    assert calls == [1, 2]


def test_auto_resume_at_waits_for_the_due_time(tmp_path: Path) -> None:
    calls: list[int] = []

    def runner(request: dict) -> dict:
        calls.append(request["attempt"])
        if len(calls) == 1:
            raise DelegationRunError("provider rate limit", failure_reason="rate_limit")
        return {"ok": True}

    store = ResumableStore(path=tmp_path / "resumable.json")
    delegator = ResumableDelegator(store, runner)
    record = delegator.start("限流后自动续跑")
    sid = record["subtask_id"]
    assert record["status"] == "resumable"
    assert record["resume_mode"] == AUTO_AT
    assert record["next_attempt_at"] > time.time()
    assert "自动续跑" in promise(record)

    early = delegator.auto_resume()
    assert early["attempted"] == []
    assert early["skipped"][0]["subtask_id"] == sid
    assert early["skipped"][0]["reason"] == "尚未到下次尝试时间。"

    store.update(sid, next_attempt_at=time.time() - 1)
    due = delegator.auto_resume()
    assert due["attempted"] == [sid]
    assert due["resumed"] == [sid]
    assert store.get(sid)["status"] == "completed"
    assert calls == [1, 2]


def test_checkpoint_is_used_to_rebuild_the_resume_request(tmp_path: Path) -> None:
    seen: list[dict] = []

    def runner(request: dict) -> dict:
        seen.append(request)
        if request["attempt"] == 1:
            raise InterruptedError("stop for checkpoint")
        assert request["resume"] is True
        assert request["checkpoint"]["cursor"] == 7
        assert request["context"] == "补充上下文"
        assert request["output_schema_digest"].startswith("sha256:")
        return {"ok": True, "cursor": request["checkpoint"]["cursor"]}

    delegator = ResumableDelegator(
        ResumableStore(path=tmp_path / "resumable.json"), runner
    )
    record = delegator.start(
        "带检查点续跑",
        context="初始上下文",
        checkpoint={"cursor": 1},
        output_schema={"type": "object"},
    )
    sid = record["subtask_id"]
    updated = delegator.checkpoint(sid, context="补充上下文", checkpoint={"cursor": 7})
    assert updated["context"] == "补充上下文"
    assert updated["checkpoint"] == {"cursor": 7}

    resumed = delegator.resume(sid)
    assert resumed["status"] == "completed"
    assert resumed["result"] == {"ok": True, "cursor": 7}
    assert seen[0]["attempt"] == 1 and seen[0]["resume"] is False
    assert seen[1]["attempt"] == 2

    with pytest.raises(ValueError, match="受保护字段"):
        delegator.checkpoint(sid, status="completed")
    with pytest.raises(ValueError, match="终态子任务"):
        delegator.checkpoint(sid, checkpoint={"late": True})


def test_resume_refuses_exhausted_attempts_and_expired_ttl(tmp_path: Path) -> None:
    def interrupted_runner(_request: dict) -> dict:
        raise InterruptedError("never completes")

    store = ResumableStore(path=tmp_path / "resumable.json")
    exhausted = ResumableDelegator(
        store, interrupted_runner, max_attempts=2, ttl_hours=48
    )
    record = exhausted.start("会用尽尝试")
    sid = record["subtask_id"]
    store.update(sid, attempts=2)  # a record that spent its last attempt elsewhere
    refused = exhausted.resume(sid)
    assert refused["resumed"] is False
    assert refused["status"] == "failed"
    assert "最大尝试次数" in refused["error"]
    assert store.get(sid)["pinned"] is False

    again = exhausted.resume(sid)
    assert again["resumed"] is False
    assert "不可续跑" in again["error"]

    expired = ResumableDelegator(
        ResumableStore(path=tmp_path / "expired.json"),
        interrupted_runner,
        max_attempts=5,
        ttl_hours=1,
    )
    old = expired.start("会过期的任务")
    old_sid = old["subtask_id"]
    expired.store.update(old_sid, created_at=time.time() - 2 * 3600)
    stale = expired.resume(old_sid)
    assert stale["resumed"] is False
    assert stale["status"] == "failed"
    assert "有效期" in stale["error"]
    assert expired.store.get(old_sid)["pinned"] is False


def test_stop_and_supersede_unpin_and_block_automatic_resume(tmp_path: Path) -> None:
    def interrupted_runner(_request: dict) -> dict:
        raise InterruptedError("pause")

    store = ResumableStore(path=tmp_path / "resumable.json")
    delegator = ResumableDelegator(store, interrupted_runner)
    stopped_record = delegator.start("将被停止")
    stopped = delegator.stop(stopped_record["subtask_id"], "用户取消")
    assert stopped["status"] == "stopped"
    assert stopped["pinned"] is False
    assert stopped["resume_mode"] is None
    assert stopped["next_attempt_at"] is None
    assert stopped["stop_reason"] == "用户取消"
    assert delegator.auto_resume()["attempted"] == []

    superseded_record = delegator.start("将被取代")
    superseded = delegator.supersede(superseded_record["subtask_id"], "父任务转向")
    assert superseded["status"] == "superseded"
    assert superseded["pinned"] is False
    assert superseded["resume_mode"] is None
    assert superseded["supersede_reason"] == "父任务转向"
    assert delegator.auto_resume()["attempted"] == []


@pytest.mark.parametrize(
    ("status", "exit_reason", "failure_reason", "expected"),
    [
        ("completed", "completed", None, ("completed", None, None)),
        ("interrupted", None, None, ("interrupted", AUTO_ON_BOOT, None)),
        ("unknown", None, None, ("resumable", AUTO_ON_BOOT, None)),
        ("failed", None, "timeout", ("resumable", AUTO_AT, 1_800_000_300.0)),
        ("failed", None, "rate_limit", ("resumable", AUTO_AT, 1_800_000_900.0)),
        ("failed", None, "auth", ("resumable", HANDOFF, None)),
        (
            "failed",
            None,
            "context_overflow",
            ("resumable", REPAIR_THEN_CONTINUE, None),
        ),
        ("failed", None, "weird_reason", ("resumable", ON_FIX, None)),
        ("stopped", None, None, ("stopped", None, None)),
    ],
)
def test_classify_covers_the_required_reasons(
    status: str, exit_reason: str | None, failure_reason: str | None, expected: tuple
) -> None:
    assert classify(status, exit_reason, failure_reason, now=1_800_000_000.0) == expected


def test_store_atomic_write_and_backup_recovery(tmp_path: Path) -> None:
    path = tmp_path / "delegation" / "resumable.json"
    store = ResumableStore(path=path)
    first = {"sub_a": {"subtask_id": "sub_a", "status": "resumable", "goal": "g1"}}
    second = {
        "sub_a": {"subtask_id": "sub_a", "status": "completed", "goal": "g1"},
        "sub_b": {"subtask_id": "sub_b", "status": "running", "goal": "g2"},
    }
    store.save(first)
    store.save(second)
    assert store.get("sub_b")["status"] == "running"
    assert not list(path.parent.glob("*.tmp"))

    backup = path.with_name(path.name + ".bak")
    assert backup.exists()
    path.write_text("{ this is not JSON", encoding="utf-8")
    recovered = ResumableStore(path=path).load()
    assert recovered["sub_a"]["status"] == "resumable"  # the last valid backup
    assert "sub_b" not in recovered

    backup.write_text("[ also broken", encoding="utf-8")
    with pytest.raises(ResumableStoreError, match="损坏"):
        ResumableStore(path=path).load()


def test_store_lock_is_cross_process_and_fails_closed(tmp_path: Path) -> None:
    script = _write_script(tmp_path, "hold_lock.py", _LOCK_SCRIPT)
    store_path = tmp_path / "delegation" / "resumable.json"
    child = subprocess.Popen(
        [sys.executable, str(script), str(CORE_ROOT), str(store_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        # The child prints only after it holds the real file lock; a blocking
        # readline is the synchronisation (no sleep polling).
        line = child.stdout.readline().strip()
        assert line == "locked"
        impatient = ResumableStore(path=store_path, lock_timeout_s=0.05)
        with pytest.raises(ResumableLockError):
            impatient.save(
                {"sub_late": {"subtask_id": "sub_late", "status": "completed"}}
            )
        patient = ResumableStore(path=store_path, lock_timeout_s=10)
        patient.save(
            {"sub_after": {"subtask_id": "sub_after", "status": "completed"}}
        )
        assert patient.get("sub_after")["status"] == "completed"
    finally:
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive cleanup
            child.kill()
            child.wait(timeout=15)
        child.stdout.close()
        child.stderr.close()
    assert child.returncode == 0


def test_delegation_outcome_roundtrip(tmp_path: Path) -> None:
    def runner(_request: dict) -> DelegationOutcome:
        return DelegationOutcome(status="completed", result={"ok": True}, attempts=1)

    delegator = ResumableDelegator(ResumableStore(path=tmp_path / "r.json"), runner)
    record = delegator.start("返回 DelegationOutcome")
    assert record["status"] == "completed"
    assert record["result"] == {"ok": True}
    outcome = delegator.outcome(record["subtask_id"])
    assert outcome.as_dict() == {
        "status": "completed",
        "result": {"ok": True},
        "attempts": 1,
        "error": None,
    }
