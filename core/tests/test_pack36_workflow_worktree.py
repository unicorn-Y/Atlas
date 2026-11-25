"""PACK-36: durable workflow recovery, controlled worktrees, and change tracking.

Every test is a real process-level exercise in a temporary directory:

* a temporary Git repository plus a two-node workflow that pauses before node 2;
  the runner is rebuilt and resumed, and node 1's side-effect counter must still
  be 1 because its durable commit is adopted instead of re-executed;
* the full observation stream is read back in strictly increasing sequence
  order, including the resumed leg and the PTC phase event;
* a real worktree is created from a pinned baseline, inspected, refused while
  dirty, merge-preflighted, and safely cleaned (branch preserved);
* ``workspace_changes`` identifies added/modified/deleted files and line counts,
  serves a hunk diff, and keeps sessions isolated;
* the legacy ``WorktreeService`` public API still works unchanged.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from atlas.deliverables.workspace_changes import (
    WorkspaceChangeError,
    WorkspaceChangeRecorder,
)
from atlas.task_artifacts import WorktreeService
from atlas.workflow.graph import node_idempotency_key
from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.observe import WorkflowObservationStream
from atlas.workflow.ptc import (
    PtcError,
    compile_ptc_workflow,
    run_ptc_workflow,
    validate_meta,
)
from atlas.workflow.scheduler import resume_workflow, run_workflow
from atlas.workflow.types import NodeResult, WorkflowGraph, WorkflowNode
from atlas.worktree import (
    WorktreeBranchUnmergedError,
    WorktreeDirtyError,
    WorktreeManager,
    WorktreePathError,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------- fixtures


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Atlas Test",
            "GIT_AUTHOR_EMAIL": "atlas@example.test",
            "GIT_COMMITTER_NAME": "Atlas Test",
            "GIT_COMMITTER_EMAIL": "atlas@example.test",
        },
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}\n{result.stdout}")
    return result


def _make_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Atlas Test")
    _git(path, "config", "user.email", "atlas@example.test")
    _git(path, "config", "commit.gpgsign", "false")
    for name, content in (files or {"base.txt": "base\n"}).items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    return path


class _CountingRunner:
    """Subagent runner whose node 1 side effect is a counter increment."""

    def __init__(self, counter: dict[str, int]) -> None:
        self.counter = counter
        self.calls: list[str] = []

    async def run(self, *, goal: str, context: str, workspace: str, model: str | None) -> NodeResult:
        self.calls.append(goal)
        if goal == "first side effect":
            self.counter["effects"] = self.counter.get("effects", 0) + 1
        return NodeResult(response=f"done: {goal}", model=model)


def _two_node_graph(repo: Path) -> WorkflowGraph:
    return WorkflowGraph(
        goal="pack36 idempotent resume",
        nodes=[
            WorkflowNode("n1", "first side effect", title="side effect"),
            WorkflowNode("n2", "second step", title="follow-up", depends_on=["n1"]),
        ],
        workspace=str(repo),
        workflow_id="pack36-resume-run",
        max_attempts=1,
    )


# ----------------------------------------------------- workflow idempotent resume


def test_pause_before_node_two_then_resume_never_repeats_node_one(tmp_path):
    repo = _make_repo(tmp_path / "workflow-repo")
    journal = WorkflowJournal(tmp_path / "workflow.db")
    counter: dict[str, int] = {}
    seen: list[dict] = []
    graph = _two_node_graph(repo)

    async def first_leg() -> object:
        runner = _CountingRunner(counter)

        async def on_event(event: dict) -> None:
            seen.append(dict(event))
            if event["type"] == "node_completed" and event.get("node_id") == "n1":
                # Cooperative pause after node 1's effect, before node 2 starts.
                journal.request_pause("pack36-resume-run")

        return await run_workflow(
            graph, runner, max_parallel=1, on_event=on_event, journal=journal
        )

    paused = asyncio.run(first_leg())
    assert paused.status == "paused"
    assert counter["effects"] == 1
    assert journal.status("pack36-resume-run") == "paused"
    assert journal.pause_requested("pack36-resume-run") is True
    assert journal.node_commit("pack36-resume-run", "n1") is not None
    assert [node.status for node in paused.graph.nodes] == ["completed", "pending"]

    resumed_seen: list[dict] = []

    async def second_leg() -> object:
        # A brand-new runner stands in for the rebuilt process; the counter is
        # shared so a duplicate execution is observable.
        runner = _CountingRunner(counter)

        async def on_event(event: dict) -> None:
            resumed_seen.append(dict(event))

        return await resume_workflow(
            "pack36-resume-run",
            runner,
            max_parallel=1,
            on_event=on_event,
            journal=journal,
        )

    resumed = asyncio.run(second_leg())
    assert resumed.status == "completed"
    assert counter["effects"] == 1, "node 1's side effect must not run twice"
    assert [node.status for node in resumed.graph.nodes] == ["completed", "completed"]

    # The complete stream replays in strictly increasing sequence order.
    events = journal.events("pack36-resume-run")
    assert [event["sequence"] for event in events] == sorted(
        event["sequence"] for event in events
    )
    assert len({event["sequence"] for event in events}) == len(events)
    types = [event["type"] for event in events]
    for required in (
        "workflow_started",
        "node_started",
        "node_completed",
        "workflow_paused",
        "workflow_resumed",
        "workflow_completed",
    ):
        assert required in types, required
    started_n1 = [
        event for event in events
        if event["type"] == "node_started" and event.get("node_id") == "n1"
    ]
    assert len(started_n1) == 1, "n1 must be dispatched exactly once across pause/resume"
    assert types.index("workflow_resumed") > types.index("workflow_paused")
    resumed_start = next(
        event["sequence"] for event in events if event["type"] == "node_started"
        and event.get("node_id") == "n2"
    )
    assert resumed_start > next(
        event["sequence"] for event in events if event["type"] == "workflow_resumed"
    )
    # The in-memory stream and the durable read agree on order and identity.
    streamed = WorkflowObservationStream(journal, "pack36-resume-run")
    assert [event["sequence"] for event in streamed.read()] == [
        event["sequence"] for event in events
    ]
    assert streamed.read() == []
    assert journal.node_commits("pack36-resume-run")["n1"]["idempotency_key"] == (
        node_idempotency_key("pack36-resume-run", "n1")
    )
    assert seen and resumed_seen


def test_committed_node_is_adopted_even_if_snapshot_was_stale(tmp_path):
    """Defence in depth: a persisted pending node with a commit must not run again."""
    repo = _make_repo(tmp_path / "stale-repo")
    journal = WorkflowJournal(tmp_path / "stale.db")
    counter: dict[str, int] = {}

    async def scenario() -> None:
        graph = WorkflowGraph(
            goal="stale snapshot", nodes=[WorkflowNode("only", "first side effect")],
            workspace=str(repo), workflow_id="pack36-stale-run", max_attempts=1,
        )

        async def on_event(event: dict) -> None:
            if event["type"] == "node_completed" and event.get("node_id") == "only":
                journal.request_pause("pack36-stale-run")

        result = await run_workflow(
            graph, _CountingRunner(counter), max_parallel=1,
            on_event=on_event, journal=journal,
        )
        assert result.status == "paused"
        assert counter["effects"] == 1

        # Simulate a crash that persisted a stale "pending" snapshot after the
        # commit record was already durable, then resume.
        stale = journal.load_graph("pack36-stale-run")
        stale.nodes[0].status = "pending"
        journal.record_event(
            stale, {"workflow_id": "pack36-stale-run", "timestamp": "x", "type": "test_stale"}
        )
        resumed = await resume_workflow(
            "pack36-stale-run", _CountingRunner(counter), max_parallel=1,
            on_event=lambda _event: None, journal=journal,
        )
        assert resumed.status == "completed"
        assert counter["effects"] == 1
        assert any(
            event["type"] == "node_adopted"
            for event in journal.events("pack36-stale-run")
        )

    asyncio.run(scenario())


# --------------------------------------------------------------- PTC orchestration


def test_ptc_compiles_meta_phases_args_and_caps(tmp_path):
    repo = _make_repo(tmp_path / "ptc-repo")
    meta = {
        "name": "audit",
        "description": "audit a repository",
        "whenToUse": "large audits",
        "phases": [{"title": "Plan", "detail": "inspect"}, {"title": "Execute"}],
    }
    graph = compile_ptc_workflow(
        meta,
        'phase("Plan")\nlog("starting")\n'
        'a = agent(args["topic"])\n'
        'b = parallel([agent("one"), agent("two")])\n'
        'phase("Execute")\nc = after(a, agent("finish"))',
        workspace=str(repo),
        args={"topic": "inspect the tree"},
        max_agents=8,
        max_items_per_call=2,
    )
    assert graph.kind == "ptc"
    assert [phase.title for phase in graph.phases] == ["Plan", "Execute"]
    assert graph.args == {"topic": "inspect the tree"}
    assert [node.phase for node in graph.nodes[:3]] == ["Plan", "Plan", "Plan"]
    assert graph.nodes[-1].phase == "Execute"
    assert graph.nodes[0].goal == "inspect the tree"
    assert graph.nodes[0].idempotency_key == node_idempotency_key(graph.workflow_id or "", "agent-1")
    assert len({node.idempotency_key for node in graph.nodes}) == len(graph.nodes)

    with pytest.raises(PtcError) as bad_meta:
        validate_meta({"name": "x", "description": "y", "unknown": True})
    assert bad_meta.value.code == "PTC_META_INVALID"

    with pytest.raises(PtcError) as agent_cap:
        compile_ptc_workflow(
            meta, 'a = agent("x")\nb = agent("y")', workspace=str(repo), max_agents=1
        )
    assert agent_cap.value.code == "PTC_AGENT_CAP"

    with pytest.raises(PtcError) as item_cap:
        compile_ptc_workflow(
            meta,
            'a = parallel([agent("x"), agent("y"), agent("z")])',
            workspace=str(repo),
            max_items_per_call=2,
        )
    assert item_cap.value.code == "PTC_ITEM_CAP"


def test_ptc_run_emits_phase_before_its_first_node_and_completes(tmp_path):
    repo = _make_repo(tmp_path / "ptc-run-repo")
    journal = WorkflowJournal(tmp_path / "ptc.db")
    counter: dict[str, int] = {}
    events: list[dict] = []

    async def scenario() -> object:
        async def on_event(event: dict) -> None:
            events.append(dict(event))

        return await run_ptc_workflow(
            {"name": "small", "description": "two agents", "phases": [{"title": "Plan"}]},
            'phase("Plan")\na = agent("first side effect")\nb = after(a, agent("second step"))',
            _CountingRunner(counter),
            workspace=str(repo),
            on_event=on_event,
            journal=journal,
            workflow_id="pack36-ptc-run",
        )

    result = asyncio.run(scenario())
    assert result.status == "completed"
    assert counter["effects"] == 1
    phase_index = next(i for i, event in enumerate(events) if event["type"] == "workflow_phase")
    start_index = next(i for i, event in enumerate(events) if event["type"] == "node_started")
    assert phase_index < start_index
    assert events[phase_index]["payload"]["title"] == "Plan"
    assert journal.events("pack36-ptc-run")[-1]["type"] == "workflow_completed"


# ------------------------------------------------------------------- worktrees


def test_worktree_create_status_diff_merge_preflight_and_cleanup(tmp_path):
    repo = _make_repo(tmp_path / "repo", {"app.txt": "one\ntwo\n"})
    base_commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    data = tmp_path / "data"
    manager = WorktreeManager(data)

    record = manager.create(repo, "sess-0001", base=base_commit, name="feat")
    worktree = Path(record.path)
    assert worktree.is_dir()
    assert record.branch == "atlas/sess0001-feat"
    assert record.base_commit == base_commit
    assert worktree.is_relative_to(repo.parent / ".atlas-worktrees" / repo.name)

    listing = manager.list(repo)
    assert listing[0]["main"] is True
    assert any(row["path"] == str(worktree) and row["branch"] == record.branch for row in listing)

    # The legacy service still exposes exactly the old signature and semantics.
    legacy = WorktreeService(data)
    legacy_status = legacy.status(repo, worktree, record.branch, record.base_commit)
    assert legacy_status["dirty"] is False
    assert legacy_status["ahead"] == 0

    status = manager.status(repo, worktree)
    assert status.dirty is False
    assert status.ahead == 0 and status.behind == 0
    assert status.branch == record.branch

    # Dirty worktree: diff sees it, cleanup refuses it.
    (worktree / "app.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    diff = manager.diff(repo, worktree)
    assert diff.total == 1
    assert diff.files[0].path == "app.txt"
    assert diff.files[0].status == "modified"
    assert diff.files[0].added == 1
    assert diff.added == 1

    with pytest.raises(WorktreeDirtyError) as dirty:
        manager.cleanup(repo, worktree)
    assert dirty.value.code == "WORKTREE_DIRTY"
    assert worktree.is_dir(), "a refused cleanup must leave the worktree in place"

    # Commit the change; the branch is now one commit ahead and mergeable.
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "worktree change")
    assert manager.status(repo, worktree).ahead == 1
    preflight = manager.merge_check(repo, worktree)
    assert preflight.mergeable is True
    assert preflight.ahead == 1
    assert preflight.conflicts == []
    assert preflight.base_dirty is False

    # Deleting an unmerged branch is refused; keeping the branch is safe.
    with pytest.raises(WorktreeBranchUnmergedError):
        manager.cleanup(repo, worktree, keep_branch=False)
    result = manager.cleanup(repo, worktree, keep_branch=True)
    assert result.removed is True
    assert result.branch_deleted is False
    assert not worktree.exists()
    assert _git(repo, "branch", "--list", record.branch).stdout.strip(), "branch must be preserved"
    assert all(row["path"] != str(worktree) for row in manager.list(repo))


def test_worktree_rejects_path_escape_and_primary_checkout(tmp_path):
    repo = _make_repo(tmp_path / "guard-repo")
    manager = WorktreeManager(tmp_path / "data")
    outside = tmp_path / "outside"

    with pytest.raises(WorktreePathError):
        manager.cleanup(repo, outside)
    with pytest.raises(WorktreePathError):
        manager.cleanup(repo, repo.parent)
    with pytest.raises(WorktreePathError):
        manager.cleanup(repo, repo)
    with pytest.raises(Exception):
        manager.create(repo, "../escape")
    with pytest.raises(Exception):
        manager.create(repo, "sess-ok", base="--upload-pack=evil")
    assert not outside.exists()


def test_legacy_worktree_service_api_is_unchanged(tmp_path):
    """The forbidden-file importers (run_drive.py / loop.py) keep working as before."""
    repo = _make_repo(tmp_path / "legacy-repo")
    service = WorktreeService(tmp_path / "legacy-data")
    created = service.create(repo, "sess-0002")
    path = Path(created["worktree_path"])
    assert path.is_dir()
    assert created["worktree_branch"] == "atlas/sess0002"
    status = service.status(repo, path, created["worktree_branch"], created["base_branch"])
    assert status["dirty"] is False
    service.remove(repo, path, created["worktree_branch"])
    assert not path.exists()


# ----------------------------------------------------------- workspace changes


def test_workspace_changes_classifies_files_counts_lines_and_isolates_sessions(tmp_path):
    repo = _make_repo(
        tmp_path / "changes-repo",
        {"same.txt": "same\n", "modify.txt": "one\ntwo\n", "delete.txt": "gone\n"},
    )
    recorder = WorkspaceChangeRecorder(tmp_path / "changes")
    recorder.begin("session-a", repo)
    index_before = _git(repo, "diff", "--cached", "--name-only").stdout
    head_before = _git(repo, "rev-parse", "HEAD").stdout

    (repo / "modify.txt").write_text("one\nTWO\nthree\n", encoding="utf-8")
    (repo / "new.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (repo / "delete.txt").unlink()

    summary = recorder.summary("session-a", repo)
    assert summary.git is True
    by_path = {change.path: change for change in summary.files}
    assert set(by_path) == {"modify.txt", "new.txt", "delete.txt"}
    assert by_path["modify.txt"].status == "modified"
    assert (by_path["modify.txt"].added, by_path["modify.txt"].deleted) == (2, 1)
    assert by_path["new.txt"].status == "added"
    assert by_path["new.txt"].added == 2
    assert by_path["delete.txt"].status == "deleted"
    assert by_path["delete.txt"].deleted == 1
    assert (summary.total, summary.added, summary.deleted) == (3, 4, 2)
    assert "same.txt" not in by_path

    # The private snapshot never touches the repository index or HEAD.
    assert _git(repo, "diff", "--cached", "--name-only").stdout == index_before
    assert _git(repo, "rev-parse", "HEAD").stdout == head_before

    file_diff = recorder.diff("session-a", "modify.txt")
    assert file_diff["kind"] == "text"
    assert file_diff["before"] is True and file_diff["after"] is True
    assert file_diff["added"] == 2 and file_diff["deleted"] == 1
    body = [line for hunk in file_diff["hunks"] for line in hunk["lines"]]
    assert "-two" in body and "+TWO" in body and "+three" in body

    # Session b starts from the current state; its isolated baseline sees only
    # the file changed afterwards.
    recorder.begin("session-b", repo)
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    summary_a = recorder.summary("session-a", repo)
    summary_b = recorder.summary("session-b", repo)
    assert "later.txt" in {change.path for change in summary_a.files}
    assert {change.path for change in summary_b.files} == {"later.txt"}
    assert summary_b.total == 1
    assert {row["session_id"] for row in recorder.sessions()} == {"session-a", "session-b"}

    recorder.discard("session-a")
    recorder.discard("session-b")
    assert recorder.sessions() == []


def test_workspace_changes_non_git_fallback_and_validation(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "old.txt").write_text("old\n", encoding="utf-8")
    recorder = WorkspaceChangeRecorder(tmp_path / "fallback-changes")
    recorder.begin("plain-session", plain)
    (plain / "old.txt").write_text("old\nnew\n", encoding="utf-8")
    (plain / "added.txt").write_text("a\nb\n", encoding="utf-8")
    summary = recorder.summary("plain-session", plain)
    assert summary.git is False
    by_path = {change.path: change for change in summary.files}
    assert by_path["added.txt"].added == 2
    assert (by_path["old.txt"].added, by_path["old.txt"].deleted) == (1, 0)
    file_diff = recorder.diff("plain-session", "added.txt")
    assert file_diff["kind"] == "text"

    with pytest.raises(WorkspaceChangeError):
        recorder.begin("../escape", plain)
    with pytest.raises(WorkspaceChangeError):
        recorder.summary("missing-session")
