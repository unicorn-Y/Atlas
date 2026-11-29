"""Superpowers bundle: ten process skills, session-start hook and marketplace entry."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.plugins import market_index
from atlas.runtime.hooks import parse_claude_hooks
from atlas.skills import parse_skill_document

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "skills" / "superpowers"

EXPECTED = {
    "brainstorming", "writing-plans", "executing-plans", "test-driven-development",
    "requesting-code-review", "receiving-code-review", "subagent-driven-development",
    "using-git-worktrees", "finishing-a-development-branch", "verification-before-completion",
}


@pytest.mark.unit
def test_all_superpowers_skills_parse_and_are_unique() -> None:
    paths = sorted(BUNDLE.glob("*/SKILL.md"))
    assert {path.parent.name for path in paths} == EXPECTED
    names: set[str] = set()
    for path in paths:
        document = parse_skill_document(path)
        assert document.valid, document.to_warning()
        info = document.frontmatter or {}
        assert info.get("category") == "superpowers"
        assert info.get("description")
        name = str(info.get("name"))
        assert name not in names
        names.add(name)
        assert info.get("triggers"), f"{path} needs at least one trigger"


@pytest.mark.unit
def test_session_start_hook_config_and_context() -> None:
    settings = json.loads((BUNDLE / "hooks" / "session-start.json").read_text(encoding="utf-8"))
    hooks = parse_claude_hooks(settings)
    assert len(hooks) == 1
    assert hooks[0]["event"] == "SessionStart"
    assert "${CLAUDE_PROJECT_DIR}" in hooks[0]["hooks"][0]["command"]

    completed = subprocess.run(
        [sys.executable, "-I", str(BUNDLE / "scripts" / "session_start.py")],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    payload = json.loads(completed.stdout)
    context = payload["hookSpecificOutput"]["additionalContext"]
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "verification-before-completion" in context
    assert "test-driven-development" in context


@pytest.mark.unit
def test_marketplace_entry_is_loadable() -> None:
    documents = market_index.load_marketplace_documents(BUNDLE)
    marketplace = documents["claude"]
    assert marketplace is not None and marketplace["valid"] is True
    assert [plugin["name"] for plugin in marketplace["plugins"]] == ["superpowers"]

    manifest = json.loads((BUNDLE / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert set(manifest["skills"]) == EXPECTED
    assert (BUNDLE / manifest["hooks"]).is_file()