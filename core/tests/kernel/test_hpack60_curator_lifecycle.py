"""HPACK-60 curator lifecycle tests: idle gate, transitions, state file, cron rewrite."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.evolution import curator_lifecycle as cl

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _item(root: Path, name: str, *, state: str = "active", days_old: float = 0,
          managed: bool = True, pinned: bool = False) -> cl.CuratorItem:
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\n---\nbody\n", encoding="utf-8")
    return cl.CuratorItem(
        name=name, path=path, managed=managed, pinned=pinned, state=state,
        last_activity=NOW - timedelta(days=days_old),
    )


@pytest.mark.unit
def test_idle_gate_boundaries():
    base = cl.CuratorSettings(last_run_at=NOW - timedelta(hours=168))
    assert cl.should_run_now(NOW, NOW - timedelta(hours=2), base) is True
    assert cl.should_run_now(NOW, NOW - timedelta(hours=1, minutes=59), base) is False
    # 间隔边界：刚好 168h 到期。
    assert cl.should_run_now(
        NOW, NOW - timedelta(hours=3), cl.CuratorSettings(last_run_at=NOW - timedelta(hours=168)),
    ) is True
    assert cl.should_run_now(
        NOW, NOW - timedelta(hours=3),
        cl.CuratorSettings(last_run_at=NOW - timedelta(hours=167, minutes=59)),
    ) is False
    # 首次观察只播种，不动库。
    assert cl.should_run_now(NOW, NOW - timedelta(days=9), cl.CuratorSettings()) is False
    assert cl.should_run_now(
        NOW, None, cl.CuratorSettings(last_run_at=NOW - timedelta(hours=200)),
    ) is True
    assert cl.should_run_now(
        NOW, NOW - timedelta(days=9),
        cl.CuratorSettings(enabled=False, last_run_at=NOW - timedelta(days=9)),
    ) is False
    assert cl.should_run_now(
        NOW, NOW - timedelta(days=9),
        cl.CuratorSettings(paused=True, last_run_at=NOW - timedelta(days=9)),
    ) is False


@pytest.mark.unit
def test_settings_from_mapping_clamps_thresholds():
    settings = cl.CuratorSettings.from_mapping({
        "interval_hours": 24, "min_idle_hours": 1,
        "stale_after_days": 40, "consolidate_after_days": 10, "archive_after_days": 5,
        "archive_dir": "C:/archive",
    })
    assert settings.interval_hours == 24
    assert settings.stale_after_days == 40
    assert settings.consolidate_after_days == 40
    assert settings.archive_after_days == 40
    assert settings.archive_dir == Path("C:/archive")
    defaults = cl.CuratorSettings.from_mapping({"interval_hours": "nope", "stale_after_days": -1})
    assert defaults.interval_hours == cl.DEFAULT_INTERVAL_HOURS
    assert defaults.stale_after_days == cl.DEFAULT_STALE_AFTER_DAYS


@pytest.mark.unit
def test_transitions_move_archive_never_delete(tmp_path):
    archive = tmp_path / ".archive"
    settings = cl.CuratorSettings(
        stale_after_days=14, consolidate_after_days=21, archive_after_days=30,
        archive_dir=archive,
    )
    archived = _item(tmp_path, "ancient", days_old=40)
    consolidated = _item(tmp_path, "middle", days_old=25)
    stale = _item(tmp_path, "stale", days_old=15)
    fresh = _item(tmp_path, "fresh", days_old=1)
    pinned = _item(tmp_path, "pinned", days_old=99, pinned=True)
    unmanaged = _item(tmp_path, "external", days_old=99, managed=False)

    actions = cl.apply_transitions(
        [archived, consolidated, stale, fresh, pinned, unmanaged], NOW, settings,
    )
    by_name = {action.name: action for action in actions}
    assert by_name["ancient"].action == "archive"
    assert by_name["ancient"].moved_to == str(archive / "ancient")
    assert not archived.path.exists()
    assert (archive / "ancient" / "SKILL.md").read_text(encoding="utf-8").startswith("---")
    assert by_name["middle"].action == "consolidate"
    assert consolidated.state == "consolidate"
    assert by_name["stale"].action == "mark_stale" and stale.state == "stale"
    assert "fresh" not in by_name  # 新近活动：不动，也不产生动作行
    assert by_name["pinned"].action == "skip_pinned"
    assert by_name["external"].action == "skip_unmanaged"
    assert pinned.path.exists() and unmanaged.path.exists()


@pytest.mark.unit
def test_transition_reactivates_and_handles_missing_dir(tmp_path):
    settings = cl.CuratorSettings(stale_after_days=14, consolidate_after_days=21,
                                  archive_after_days=30)
    stale = _item(tmp_path, "back", state="stale", days_old=1)
    assert cl.apply_transitions([stale], NOW, settings)[0].action == "reactivate"
    assert stale.state == "active"

    orphan = cl.CuratorItem(
        name="gone", path=tmp_path / "gone", last_activity=NOW - timedelta(days=90),
    )
    action = cl.apply_transitions([orphan], NOW, settings)[0]
    assert action.action == "archive_missing"
    assert action.error == "技能目录不存在"


@pytest.mark.unit
def test_state_file_is_atomic_and_persistent(tmp_path):
    path = cl.state_path(tmp_path)
    state = cl.LifecycleState(run_count=2, counts={"archived": 3})
    cl.save_state(path, state)
    state.mark_run(NOW, "整理完成")
    cl.save_state(path, state)

    loaded = cl.load_state(path)
    assert loaded.run_count == 3
    assert loaded.last_run_at == NOW.isoformat()
    assert loaded.last_run_summary == "整理完成"
    assert loaded.counts == {"archived": 3}
    assert list(tmp_path.iterdir()) == [path]  # 原子写没有留下临时文件

    path.write_text("{not json", encoding="utf-8")
    assert cl.load_state(path).run_count == 0
    assert cl.load_state(tmp_path / "absent.json").last_run_at is None


@pytest.mark.unit
def test_cron_refs_rewrite_word_boundaries():
    renames = {"alpha": "gamma", "beta": None}
    text = "每天跑 alpha，再跑 alphabet；周末 beta 任务，beta2 不算。"
    updated, tokens = cl.rewrite_cron_refs(text, renames)
    assert tokens == 2
    assert "alpha，" not in updated and "gamma" in updated
    assert "alphabet" in updated and "beta2" in updated
    assert "；周末" in updated and "beta " not in updated
    assert updated.count("，") <= 2
    # 幂等：第二次没有命中。
    again, again_tokens = cl.rewrite_cron_refs(updated, renames)
    assert again == updated and again_tokens == 0


@pytest.mark.unit
def test_cron_records_rewrite_and_report_counts():
    records = [
        {"id": "job-1", "skills": ["alpha", "beta", "other"], "prompt": "use alpha daily"},
        {"id": "job-2", "skill": "alpha", "command": "echo beta"},
        {"id": "job-3", "prompt": "unrelated"},
    ]
    updated, report = cl.rewrite_cron_records(records, {"alpha": "gamma", "beta": None})
    assert updated[0]["skills"] == ["gamma", "other"]
    assert updated[0]["prompt"] == "use gamma daily"
    assert updated[1]["skill"] == "gamma"
    assert updated[1]["command"] == "echo"
    assert updated[2] == records[2]
    assert records[0]["skills"] == ["alpha", "beta", "other"]  # 入参未被修改
    assert report.tokens == 5
    assert report.records_touched == 2
    assert report.as_dict()["rewrites"] == [{"from": "alpha", "to": "gamma"},
                                            {"from": "beta", "to": None}]


@pytest.mark.unit
def test_consolidation_plan_is_bounded_to_candidates(tmp_path):
    settings = cl.CuratorSettings(archive_dir=tmp_path / ".archive")
    alpha = _item(tmp_path, "alpha", days_old=30)
    beta = _item(tmp_path, "beta", days_old=1)
    pinned = _item(tmp_path, "pinned", pinned=True)
    candidates = [alpha, beta, pinned]
    prompt = cl.consolidation_prompt(candidates)
    assert "alpha" in prompt and "beta" in prompt and "pinned" in prompt
    assert "绝不删除" in prompt

    outcome = cl.apply_consolidation_plan(
        [
            cl.ConsolidationPlanEntry("merge", "alpha", "beta"),
            cl.ConsolidationPlanEntry("merge", "beta", "ghost"),
            cl.ConsolidationPlanEntry("archive", "outsider"),
            cl.ConsolidationPlanEntry("delete", "beta"),
            cl.ConsolidationPlanEntry("archive", "pinned"),
            cl.ConsolidationPlanEntry("patch", "beta"),
        ],
        candidates, now=NOW, settings=settings,
    )
    assert [(action.action, action.name) for action in outcome.accepted] == [
        ("merge", "alpha"), ("patch", "beta"),
    ]
    assert outcome.rejected == (
        ("beta", "merge_target_not_a_candidate"),
        ("outsider", "unknown_candidate"),
        ("beta", "unsupported_action:delete"),
        ("pinned", "pinned"),
    )
    assert alpha.merged_into == "beta" and alpha.state == "merged"
    assert beta.path.exists() and pinned.path.exists()
    assert not (tmp_path / ".archive").exists()
