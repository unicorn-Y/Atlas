"""HPACK-61: the command ledger and its cross-surface ``--check`` drift gate.

The ledger is compared with the real repository (must be clean) and with synthetic
source trees for both drift directions: a declared command missing from a surface, and a
surface command missing from the ledger. The check is also proved to write nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.check_command_parity import (
    ParitySourceError,
    check_parity,
    cli_commands,
    extract_surface,
    load_sources,
    main,
)

from atlas.runtime.command_registry import (
    COMMAND_REGISTRY,
    SURFACE_ACP,
    SURFACE_CHANNEL,
    SURFACE_CLI,
    CommandSpec,
    RegistryError,
    assert_valid_registry,
    by_name,
    completion_rows,
    help_rows,
    slack_commands,
    surface_names,
    telegram_commands,
    validate_registry,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]

SYNTHETIC_CLI = """
import click

@click.group()
def main():
    pass

@main.command("desktop")
def desktop_command():
    pass

main.add_command(desktop_command, "gui")

@main.command("verify")
def verify_command():
    pass
"""

SYNTHETIC_ACP = """
async def dispatch(method):
    if method == "initialize":
        return None
    if method in {"session/new", "session/prompt"}:
        return None
"""

SYNTHETIC_CHANNEL = """
_CONTROL_COMMANDS = frozenset({"/stop"})
"""


def _small_registry() -> list[CommandSpec]:
    return [
        CommandSpec("verify", surfaces=frozenset({SURFACE_CLI})),
        CommandSpec("desktop", aliases=("gui",), surfaces=frozenset({SURFACE_CLI})),
        CommandSpec("initialize", surfaces=frozenset({SURFACE_ACP})),
        CommandSpec("session/new", surfaces=frozenset({SURFACE_ACP})),
        CommandSpec("session/prompt", surfaces=frozenset({SURFACE_ACP})),
        CommandSpec("stop", surfaces=frozenset({SURFACE_CHANNEL})),
    ]


def _sources() -> dict[str, str]:
    return {"cli": SYNTHETIC_CLI, "acp": SYNTHETIC_ACP, "channel": SYNTHETIC_CHANNEL}


def _write_tree(root: Path) -> None:
    files = {
        "core/atlas/cli.py": SYNTHETIC_CLI,
        "core/atlas/tools/app_server.py": SYNTHETIC_ACP,
        "core/atlas/channels/burst_control.py": SYNTHETIC_CHANNEL,
    }
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def test_registry_is_coherent():
    assert validate_registry() == []
    assert_valid_registry()
    names = surface_names(SURFACE_CLI)
    assert "verify" in names and "gui" in names
    assert any(spec.surfaces == {SURFACE_CHANNEL} for spec in COMMAND_REGISTRY)
    assert any(spec.surfaces == {SURFACE_ACP} for spec in COMMAND_REGISTRY)


def test_by_name_resolves_names_aliases_and_channel_forms():
    assert by_name("desktop").name == "desktop"
    assert by_name("gui").name == "desktop"
    assert by_name("/stop").name == "stop"
    assert by_name("stop@AtlasBot").name == "stop"
    assert by_name("session/new").name == "session/new"
    assert by_name("not-a-command") is None
    assert by_name("") is None


def test_help_rows_are_derived_from_the_table():
    rows = help_rows()
    headings = [row for row in rows if row.startswith("[")]
    assert headings == ["[CLI]", "[ACP / app-server]", "[Channel]"]
    assert sum(1 for row in rows if " — " in row) == len(COMMAND_REGISTRY)
    assert any(row.startswith("  atlas desktop (gui)") for row in rows)


def test_completion_and_messaging_rows_are_derived():
    completion = completion_rows()
    assert "verify" in completion
    assert "gui" in completion
    assert "session/new" not in completion
    assert telegram_commands() == slack_commands()
    assert ("stop", "Stop the sender's own run in this chat.") in telegram_commands()
    assert all("/" not in name for name, _ in telegram_commands())


def test_duplicate_aliases_are_rejected():
    bad = [
        CommandSpec("alpha", aliases=("shared",), surfaces=frozenset({SURFACE_CLI})),
        CommandSpec("beta", aliases=("shared",), surfaces=frozenset({SURFACE_CLI})),
    ]
    problems = validate_registry(bad)
    assert any("duplicate command name 'shared'" in problem for problem in problems)
    with pytest.raises(RegistryError):
        assert_valid_registry(bad)


def test_unknown_surface_and_empty_usage_are_rejected():
    unknown = [CommandSpec("alpha", surfaces=frozenset({"desktop"}))]
    assert any("unknown surface" in problem for problem in validate_registry(unknown))
    bad_usage = [
        CommandSpec(
            "alpha",
            summary="x",
            usage="alpha",
            category="CLI",
            surfaces=frozenset({SURFACE_CLI}),
        )
    ]
    assert any("usage must start with" in problem for problem in validate_registry(bad_usage))


def test_real_repository_has_no_drift():
    assert main(["--check", "--repo", str(REPO_ROOT)]) == 0


def test_synthetic_tree_parity_is_clean():
    report = check_parity(registry=_small_registry(), sources=_sources())
    assert report.ok, report.render()
    assert report.surface_commands["cli"] == frozenset({"desktop", "gui", "verify"})


def test_missing_in_source_drift_is_detected():
    registry = [*_small_registry(), CommandSpec("completion", surfaces=frozenset({SURFACE_CLI}))]
    report = check_parity(registry=registry, sources=_sources())
    assert not report.ok
    assert any(
        drift.kind == "missing-in-source"
        and drift.command == "completion"
        and drift.surface == "cli"
        for drift in report.drift
    )


def test_unregistered_drift_is_detected_and_allowlisted():
    sources = dict(_sources())
    sources["cli"] = SYNTHETIC_CLI + '\n@main.command("brand-new")\ndef brand_new():\n    pass\n'
    report = check_parity(registry=_small_registry(), sources=sources)
    assert any(
        drift.kind == "unregistered" and drift.command == "brand-new" for drift in report.drift
    )
    allowed = check_parity(
        registry=_small_registry(),
        sources=sources,
        allow_unregistered={"cli": {"brand-new"}},
    )
    assert allowed.ok, allowed.render()


def test_load_sources_reads_a_real_tree_and_extraction_is_honest():
    import tempfile

    with tempfile.TemporaryDirectory(prefix="atlas-parity-") as directory:
        root = Path(directory)
        _write_tree(root)
        sources = load_sources(root)
        report = check_parity(registry=_small_registry(), sources=sources)
        assert report.ok, report.render()
        assert load_sources(root, {"cli": "core/atlas/cli.py"}).keys() == {"cli"}


def test_cli_alias_registration_and_acp_client_responses():
    names = cli_commands(SYNTHETIC_CLI)
    assert names == frozenset({"desktop", "gui", "verify"})
    responses = 'if method == "approval/response": pass\nif method == "initialize": pass\n'
    assert extract_surface("acp", responses) == frozenset({"initialize"})


def test_check_mode_writes_nothing():
    import tempfile

    with tempfile.TemporaryDirectory(prefix="atlas-parity-") as directory:
        root = Path(directory)
        _write_tree(root)
        before = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
        exit_code = main(["--check", "--repo", str(root)])
        after = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
        assert before == after
        assert exit_code == 1, "the synthetic tree lacks most of the real ledger"


def test_unknown_surface_is_an_explicit_error():
    with pytest.raises(ParitySourceError):
        extract_surface("desktop", "anything")
