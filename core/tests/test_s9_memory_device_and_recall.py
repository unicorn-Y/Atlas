from __future__ import annotations

import asyncio
import json

from fastapi import HTTPException

from atlas.api import memory_library_router as router
from atlas.memory.library import MemoryLibrary
from atlas.memory.library.dream import _project_rules
from atlas.memory.library.store import ME, Entry


def test_recall_ledger_is_session_local_and_returns_time_anchor(tmp_path):
    library = MemoryLibrary(tmp_path)
    library.add_entry(ME, "用户喜欢简洁的摘要")

    first = library.recall("普通问题", session_id="session-a")
    second = library.recall("普通问题", session_id="session-a")
    other = library.recall("普通问题", session_id="session-b")

    assert "用户喜欢简洁的摘要" in first["resident"]
    assert "用户喜欢简洁的摘要" not in second["resident"]
    assert "用户喜欢简洁的摘要" in other["resident"]
    assert first["time_anchor"]["local"]
    assert first["time_anchor"]["utc"].endswith("+00:00")
    assert first["session_id"] == "session-a"
    assert "长会话中的相对日期均以此时间为准" in first["system_block"]


def test_device_settings_overrides_are_independent_and_validate_ids(monkeypatch):
    settings = {"memory_library_devices": {"desktop-one": {"enabled": False}}}
    monkeypatch.setattr(router, "load_user_settings", lambda: json.loads(json.dumps(settings)))

    async def exercise():
        one = await router.get_device_memory_settings("desktop-one")
        two = await router.get_device_memory_settings("desktop-two")
        assert one["enabled"] is False and one["is_overridden"] is True
        assert two["enabled"] is True and two["is_overridden"] is False

        monkeypatch.setattr(router, "save_user_settings", lambda value: settings.update(value))
        await router.put_device_memory_settings(router.DeviceMemorySettings(
            device_id="desktop-two", enabled=False,
        ))
        assert settings["memory_library_devices"]["desktop-one"]["enabled"] is False
        assert settings["memory_library_devices"]["desktop-two"]["enabled"] is False
        try:
            await router.get_device_memory_settings("../bad")
        except HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("invalid device id must be rejected")

    asyncio.run(exercise())


def test_dream_reads_project_rules_and_marks_them_authoritative(tmp_path):
    project = tmp_path / "workspace"
    project.mkdir()
    rules = project / "CLAUDE.md"
    rules.write_text("Never write generated files into source directories.", encoding="utf-8")
    source = project / "src" / "module.py"
    entry = Entry(id="episode-1", text="Generated a file under src", files=[str(source)])

    found = _project_rules([entry])

    assert found == [{
        "path": str(rules),
        "content": "Never write generated files into source directories.",
    }]
