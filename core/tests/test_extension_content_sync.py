"""Content-level extension sync: packages, conflict merge, apply and new sources."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import settings_export_router as transfer
from atlas.runtime import extension_sync
from atlas.runtime.external_import import import_external, scan_external

pytestmark = pytest.mark.unit


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _atlas_home(root: Path, *, skill_body: str = "Alpha paragraph.") -> Path:
    _write(
        root / "skills" / "reports" / "SKILL.md",
        f"---\nname: reports\nversion: 2.0.0\n---\n{skill_body}\n",
    )
    _write(root / "skills" / "reports" / "helper.md", "Helper notes.\n")
    _write(
        root / "data" / "commands" / "deploy.md", "---\ndescription: Deploy\n---\nRun the deploy.\n"
    )
    _write(
        root / "data" / "agents" / "reviewer.md",
        "---\nname: reviewer\ndescription: Review\n---\nReview the code.\n",
    )
    _write(
        root / "data" / "hooks.toml",
        '[[hooks]]\nid = "hook-1"\nevent = "tool.after"\n'
        'command = "echo local"\ntimeout_s = 30\nenabled = true\n',
    )
    _write(
        root / "config" / "atlas.toml",
        '[tools.servers.demo]\ntransport = "stdio"\ncommand = "npx"\n'
        'args = ["-y", "demo"]\nenv = { API_TOKEN = "{{secret:IMPORT_TOKEN}}" }\n',
    )
    return root


def _package(**kwargs):
    return extension_sync.build_package(
        atlas_home=kwargs.pop("atlas_home"),
        data_root=kwargs.pop("data_root"),
        preferences=kwargs.pop(
            "preferences", {"selected_model": "model-a", "subagents_enabled": True}
        ),
        **kwargs,
    )


def test_export_carries_real_content_and_never_secret_values(tmp_path: Path) -> None:
    source = _atlas_home(tmp_path / "source")
    package = _package(atlas_home=source, data_root=source / "data")

    skills = {row["id"]: row for row in package["categories"]["skills"]}
    assert skills["reports"]["version"] == "2.0.0"
    assert skills["reports"]["content"]["files"]["SKILL.md"].endswith("Alpha paragraph.\n")
    assert skills["reports"]["content"]["files"]["helper.md"] == "Helper notes.\n"

    commands = {row["id"]: row for row in package["categories"]["custom_commands"]}
    assert commands["deploy"]["content"]["body"].strip() == "Run the deploy."

    agents = {row["id"]: row for row in package["categories"]["subagents"]}
    assert "Review the code." in agents["reviewer"]["content"]["markdown"]

    hooks = {row["id"]: row for row in package["categories"]["hooks"]}
    assert hooks["hook-1"]["content"]["command"] == "echo local"

    mcp = {row["id"]: row for row in package["categories"]["mcp_servers"]}
    assert mcp["demo"]["content"]["envKeys"] == ["API_TOKEN"]
    assert mcp["demo"]["content"]["command"] == "npx"

    # The package can name the secret key but must never carry its value.
    encoded = json.dumps(package, ensure_ascii=False)
    assert "{{secret:IMPORT_TOKEN}}" not in encoded
    assert "API_TOKEN" in encoded
    assert extension_sync.validate_package(package) is package


def test_package_hash_is_deterministic_and_tampering_fails(tmp_path: Path) -> None:
    source = _atlas_home(tmp_path / "source")
    first = _package(atlas_home=source, data_root=source / "data")
    second = _package(atlas_home=source, data_root=source / "data")
    assert first["package_hash"] == second["package_hash"]
    assert first["package_hash"] == extension_sync.package_hash(first)

    tampered = json.loads(json.dumps(first))
    tampered["categories"]["custom_commands"][0]["content"]["body"] = "evil"
    with pytest.raises(extension_sync.ExtensionSyncError, match="package_hash"):
        extension_sync.validate_package(tampered)


def test_preview_preselects_merge_for_text_and_keep_local_for_executables(tmp_path: Path) -> None:
    source = _atlas_home(tmp_path / "source")
    target = _atlas_home(tmp_path / "target", skill_body="Beta paragraph.")
    (target / "data" / "commands" / "deploy.md").unlink()
    (target / "data" / "agents" / "reviewer.md").unlink()
    _write(
        target / "data" / "hooks.toml",
        '[[hooks]]\nid = "hook-1"\nevent = "tool.after"\n'
        'command = "echo target"\ntimeout_s = 30\nenabled = true\n',
    )
    _write(
        target / "config" / "atlas.toml",
        '[tools.servers.demo]\ntransport = "stdio"\ncommand = "other"\nargs = []\n',
    )
    package = _package(atlas_home=source, data_root=source / "data")

    preview = extension_sync.preview_package(
        package,
        atlas_home=target,
        data_root=target / "data",
        preferences={"selected_model": "model-b"},
    )
    rows = {row["key"]: row for row in preview["items"]}
    assert rows["skills:reports"]["status"] == "conflict"
    assert rows["skills:reports"]["preselect"] == "merge"
    assert rows["skills:reports"]["mergeable"] is True
    assert rows["hooks:hook-1"]["preselect"] == "keep-local"
    assert rows["hooks:hook-1"]["executable"] is True
    assert rows["mcp_servers:demo"]["preselect"] == "keep-local"
    assert rows["preferences:selected_model"]["preselect"] == "keep-local"
    assert rows["custom_commands:deploy"]["status"] == "new"
    assert rows["custom_commands:deploy"]["preselect"] == "use-remote"
    assert preview["counts"]["conflict"] == 4  # skill, hook, MCP server, selected_model
    assert preview["counts"]["new"] == 3  # command, agent, secondary preference
    assert preview["preview_hash"]


def test_apply_merges_skill_and_keeps_executables_local(tmp_path: Path) -> None:
    source = _atlas_home(tmp_path / "source")
    target = _atlas_home(tmp_path / "target", skill_body="Beta paragraph.")
    _write(
        target / "data" / "hooks.toml",
        '[[hooks]]\nid = "hook-1"\nevent = "tool.after"\n'
        'command = "echo target"\ntimeout_s = 30\nenabled = true\n',
    )
    package = _package(atlas_home=source, data_root=source / "data")
    preview = extension_sync.preview_package(
        package,
        atlas_home=target,
        data_root=target / "data",
        preferences={"selected_model": "model-b"},
    )
    applied = extension_sync.apply_package(
        package,
        resolutions={},
        atlas_home=target,
        data_root=target / "data",
        preferences={"selected_model": "model-b"},
        preferences_apply=lambda values: sorted(values),
        preview_hash=preview["preview_hash"],
    )

    merged_skill = (target / "skills" / "reports" / "SKILL.md").read_text(encoding="utf-8")
    assert "Beta paragraph." in merged_skill
    assert "Alpha paragraph." in merged_skill
    assert "skills:reports" in applied["merged"]
    # Divergent hook/MCP/preference rows keep the local copy.
    hook_text = (target / "data" / "hooks.toml").read_text(encoding="utf-8")
    assert "echo target" in hook_text
    assert "echo local" not in hook_text
    assert "hooks:hook-1" in applied["conflicts"]
    assert "preferences:selected_model" in applied["conflicts"]
    assert (target / "data" / "agents" / "reviewer.md").is_file()


def test_explicit_use_remote_replaces_and_preview_hash_is_enforced(tmp_path: Path) -> None:
    source = _atlas_home(tmp_path / "source")
    target = _atlas_home(tmp_path / "target", skill_body="Beta paragraph.")
    package = _package(atlas_home=source, data_root=source / "data")
    preview = extension_sync.preview_package(
        package,
        atlas_home=target,
        data_root=target / "data",
        preferences={"selected_model": "model-a"},
        resolutions={"skills:reports": "use-remote"},
    )
    applied = extension_sync.apply_package(
        package,
        resolutions={"skills:reports": "use-remote"},
        atlas_home=target,
        data_root=target / "data",
        preferences={"selected_model": "model-a"},
        preferences_apply=lambda values: sorted(values),
        preview_hash=preview["preview_hash"],
    )
    assert applied["applied"]
    assert (
        (target / "skills" / "reports" / "SKILL.md")
        .read_text(encoding="utf-8")
        .strip()
        .endswith("Alpha paragraph.")
    )
    assert "Beta paragraph." not in (target / "skills" / "reports" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    with pytest.raises(extension_sync.ExtensionSyncError, match="预览内容已变化"):
        extension_sync.apply_package(
            package,
            resolutions={"skills:reports": "use-remote"},
            atlas_home=target,
            data_root=target / "data",
            preferences={"selected_model": "model-b"},
            preview_hash=preview["preview_hash"],
        )


def test_bidirectional_round_trip(tmp_path: Path) -> None:
    left = _atlas_home(tmp_path / "left")
    right = tmp_path / "right"
    package = _package(atlas_home=left, data_root=left / "data")
    preview = extension_sync.preview_package(
        package, atlas_home=right, data_root=right / "data", preferences={}
    )
    extension_sync.apply_package(
        package,
        resolutions={},
        atlas_home=right,
        data_root=right / "data",
        preferences={},
        preferences_apply=lambda values: sorted(values),
        preview_hash=preview["preview_hash"],
    )
    exported_back = _package(atlas_home=right, data_root=right / "data")
    for category in extension_sync.CONTENT_CATEGORIES:
        forward = {row["id"]: row["content"] for row in package["categories"][category]}
        backward = {row["id"]: row["content"] for row in exported_back["categories"][category]}
        # Preferences supplied only on the forward package.
        if category == "preferences":
            continue
        assert forward == backward, category
    second = extension_sync.preview_package(
        exported_back,
        atlas_home=left,
        data_root=left / "data",
        preferences={"selected_model": "model-a", "subagents_enabled": True},
    )
    assert second["counts"]["conflict"] == 0
    assert second["counts"]["applying"] == 0


def test_apply_refuses_path_traversal(tmp_path: Path) -> None:
    target = tmp_path / "target"
    package = {
        "format": extension_sync.FORMAT,
        "version": extension_sync.VERSION,
        "categories": {
            "skills": [
                {
                    "id": "../escape",
                    "version": "1",
                    "digest": "x",
                    "content": {"files": {"SKILL.md": "bad"}},
                }
            ],
        },
    }
    package["package_hash"] = extension_sync.package_hash(package)
    with pytest.raises(extension_sync.ExtensionSyncError, match="向上穿越"):
        extension_sync.apply_package(
            package,
            resolutions={"skills:../escape": "use-remote"},
            atlas_home=target,
            data_root=target / "data",
            preferences={},
        )


# --------------------------------------------------------------------------- API surface


class _ModelManager:
    def list_models(self) -> list[dict[str, str]]:
        return [{"id": "model-a"}]


def test_content_endpoints_export_preview_apply(tmp_path: Path, monkeypatch) -> None:
    source = _atlas_home(tmp_path / "source")
    target = _atlas_home(tmp_path / "target", skill_body="Beta paragraph.")
    # The package is built from the source device.
    monkeypatch.setattr(transfer, "_content_roots", lambda: (source, source / "data"))
    monkeypatch.setattr(
        transfer, "_content_preferences", lambda services: {"selected_model": "model-a"}
    )
    monkeypatch.setattr(
        transfer, "_apply_content_preferences", lambda services, values: sorted(values)
    )
    services = SimpleNamespace(model_mgr=_ModelManager(), plugin_runtime=None)

    package = asyncio.run(
        transfer.export_sync_content(
            transfer.ContentExportRequest(categories=["skills", "custom_commands", "hooks"]),
            services,
        )
    )
    assert package["format"] == "atlas-extension-sync"

    # Preview and apply happen on the target device.
    monkeypatch.setattr(transfer, "_content_roots", lambda: (target, target / "data"))
    monkeypatch.setattr(
        transfer, "_content_preferences", lambda services: {"selected_model": "model-b"}
    )
    preview = asyncio.run(
        transfer.preview_sync_content(
            transfer.ContentPreviewRequest(package=package),
            services,
        )
    )
    rows = {row["key"]: row for row in preview["items"]}
    assert rows["skills:reports"]["preselect"] == "merge"

    result = asyncio.run(
        transfer.apply_sync_content(
            transfer.ContentApplyRequest(
                package=package,
                resolutions={},
                preview_hash=preview["preview_hash"],
            ),
            services,
        )
    )
    assert result["counts"]["merged"] == 1
    assert "Alpha paragraph." in (target / "skills" / "reports" / "SKILL.md").read_text(
        encoding="utf-8"
    )


# --------------------------------------------------------------------------- extra sources


def _external_home(home: Path) -> Path:
    _write(
        home / ".codeium" / "windsurf" / "mcp_config.json",
        json.dumps(
            {
                "mcpServers": {"wf": {"command": "npx", "args": ["-y", "wf-server"]}},
            }
        ),
    )
    _write(home / ".codeium" / "windsurf" / "memories" / "global_rules.md", "# Rule\n\nUse tabs.\n")
    _write(
        home / ".codeium" / "windsurf" / "skills" / "wf-skill" / "SKILL.md",
        "---\nname: wf-skill\n---\nWind rule.\n",
    )
    _write(home / ".codeium" / "windsurf" / "global_workflows" / "release.md", "Release flow.\n")

    _write(
        home / ".continue" / "config.yaml",
        "model: cont-model\nmcpServers:\n  cont:\n    command: npx\n"
        "    args: ['-y', 'cont-server']\n",
    )
    _write(home / ".continue" / "rules" / "style.md", "# Style\n\nShort lines.\n")
    _write(home / ".continue" / "prompts" / "explain.prompt", "Explain the code.\n")

    _write(
        home / ".qwen" / "settings.json",
        json.dumps(
            {
                "mcpServers": {"qwen": {"command": "uvx", "args": ["qwen-server"]}},
            }
        ),
    )
    _write(home / ".qwen" / "QWEN.md", "# Qwen\n\nAnswer in Chinese.\n")
    _write(home / ".qwen" / "commands" / "summarize.md", "Summarize.\n")

    _write(
        home / ".config" / "opencode" / "opencode.json",
        json.dumps(
            {
                "mcp": {
                    "oc": {
                        "type": "local",
                        "command": ["npx", "-y", "oc-server"],
                        "environment": {"OC_TOKEN": "secret"},
                    }
                },
            }
        ),
    )
    _write(home / ".config" / "opencode" / "agent" / "reviewer.md", "Review aggressively.\n")
    _write(home / ".config" / "opencode" / "command" / "ship.md", "Ship it.\n")
    _write(home / ".config" / "opencode" / "AGENTS.md", "# OpenCode\n\nKeep diffs small.\n")

    _write(
        home / ".kiro" / "settings" / "mcp.json",
        json.dumps(
            {
                "mcpServers": {"kiro": {"command": "kiro-server"}},
            }
        ),
    )
    _write(home / ".kiro" / "steering" / "rules.md", "# Steering\n\nPrefer tests.\n")
    return home


@pytest.mark.parametrize(
    "source,expected",
    [
        (
            "windsurf",
            {"mcp": "wf", "skills": "wf-skill", "commands": "release", "rules": "global_rules"},
        ),
        ("continue", {"mcp": "cont", "commands": "explain", "rules": "style"}),
        ("qwen", {"mcp": "qwen", "rules": "QWEN.md", "commands": "summarize"}),
        ("opencode", {"mcp": "oc", "agents": "reviewer", "commands": "ship"}),
        ("kiro", {"mcp": "kiro", "rules": "rules"}),
    ],
)
def test_new_sources_scan_local_layouts(
    tmp_path: Path, source: str, expected: dict[str, str]
) -> None:
    home = _external_home(tmp_path / "home")
    workspace = tmp_path / "workspace"
    atlas_home = tmp_path / "atlas"
    scan = scan_external(source, workspace=workspace, atlas_home=atlas_home, source_home=home)
    assert scan["source"] == source
    by_kind: dict[str, list[dict]] = {}
    for item in scan["items"]:
        by_kind.setdefault(item["kind"], []).append(item)
    for kind, name in expected.items():
        matches = by_kind.get(kind, [])
        assert any(name in str(item["name"]) for item in matches), (source, kind, matches)
    assert scan["sources"]
    # Only importable items are selected below; conflicts stay local by default.
    picked = [item for item in scan["items"] if item["action"] == "import"]
    result = import_external(
        source, picked, workspace=workspace, atlas_home=atlas_home, source_home=home
    )
    assert result["imported"] > 0
    if source == "windsurf":
        assert (atlas_home / "skills" / "wf-skill" / "SKILL.md").is_file()
        assert (atlas_home / "data" / "commands" / "release.md").is_file()
    if source == "opencode":
        # The command array is normalized into command + args on import.
        config = (atlas_home / "config" / "atlas.toml").read_text(encoding="utf-8")
        assert "oc-server" in config
        assert (atlas_home / "data" / "agents" / "reviewer.md").is_file()


def test_source_list_covers_more_agents_and_rejects_unknown(tmp_path: Path) -> None:
    from atlas.api.plugins_router import _EXTERNAL_IMPORT_SOURCES
    from atlas.runtime.external_import import SOURCES

    # The API allowlist must not drift from the scanner's supported list.
    assert _EXTERNAL_IMPORT_SOURCES == set(SOURCES)
    assert len(SOURCES) >= 13
    assert {
        "windsurf",
        "continue",
        "goose",
        "qwen",
        "opencode",
        "trae",
        "kiro",
        "roo",
        "augment",
        "codebuddy",
    } <= set(SOURCES)
    with pytest.raises(ValueError):
        scan_external("not-a-source", atlas_home=tmp_path / "atlas")
