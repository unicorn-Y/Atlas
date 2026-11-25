"""HPACK-61: the code-health ratchet against real temporary git repositories.

Every scenario commits a real base and head to a throwaway repository and runs the
public ``python -m scripts.code_health --check`` entry point in-process. No git or
measurement tool is mocked: the ratchet reads the blobs with ``git show`` and measures
the real source.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts.code_health.__main__ import main
from scripts.code_health.compare import Change, compare
from scripts.code_health.config import ENFORCEMENT_MODES, parse_enforcement
from scripts.code_health.py_rules import measure_many

pytestmark = pytest.mark.unit


def _git(repo: Path, *args: str) -> str:
    process = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if process.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {process.stderr}")
    return process.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ratchet@example.invalid")
    _git(repo, "config", "user.name", "Ratchet")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _big(name: str = "big", lines: int = 350) -> str:
    body = "\n".join(f"    value_{index} = {index}" for index in range(lines - 1))
    return f"def {name}():\n{body}\n"


def _check(repo: Path, base: str, head: str, *extra: str) -> int:
    return main(
        ["--check", "--base", base, "--head", head, "--repo", str(repo), *extra]
    )


def test_growth_over_an_existing_cap_fails(tmp_path, capsys):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": _big(lines=350)})
    head = _commit(repo, {"pkg/mod.py": _big(lines=352)}, "grow")
    assert _check(repo, base, head) == 1
    output = capsys.readouterr().out
    assert "FUNC_LINES" in output
    assert "may only go down" in output


def test_reduction_under_the_target_band_passes(tmp_path, capsys):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": _big(lines=350)})
    head = _commit(repo, {"pkg/mod.py": _big(lines=340)}, "shrink")
    assert _check(repo, base, head) == 0
    assert "0 blocking" in capsys.readouterr().out


def test_moved_function_keeps_its_cap_and_old_debt(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/a.py": _big(lines=350)})
    head = _commit(
        repo,
        {"pkg/a.py": "VALUE = 1\n", "pkg/b.py": _big(lines=350)},
        "move",
    )
    assert _check(repo, base, head) == 0


def test_moved_and_grown_function_fails(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/a.py": _big(lines=350)})
    head = _commit(
        repo,
        {"pkg/a.py": "VALUE = 1\n", "pkg/b.py": _big(lines=351)},
        "move and grow",
    )
    assert _check(repo, base, head) == 1


def test_copy_is_new_debt(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/a.py": _big(lines=350)})
    head = _commit(
        repo,
        {"pkg/a.py": _big(lines=350), "pkg/b.py": _big(name="big_copy", lines=350)},
        "copy",
    )
    assert _check(repo, base, head) == 1


def test_new_file_must_meet_the_target(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    head = _commit(repo, {"pkg/mod.py": "VALUE = 1\n", "pkg/new.py": _big(lines=310)})
    assert _check(repo, base, head) == 1


def test_new_class_over_the_method_cap_fails(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    methods = "\n".join(
        f"    def method_{index}(self):\n        return {index}" for index in range(26)
    )
    head = _commit(
        repo,
        {"pkg/mod.py": "VALUE = 1\n", "pkg/wide.py": f"class Wide:\n{methods}\n"},
    )
    assert _check(repo, base, head) == 1


def test_pattern_multiset_fix_one_add_another_still_fails(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(
        repo,
        {
            "pkg/guard.py": (
                "def first():\n"
                "    try:\n"
                "        return 1\n"
                "    except:\n"
                "        return 0\n"
            )
        },
    )
    head = _commit(
        repo,
        {
            "pkg/guard.py": (
                "def first():\n"
                "    try:\n"
                "        return 1\n"
                "    finally:\n"
                "        pass\n"
                "\n"
                "def second():\n"
                "    try:\n"
                "        return 2\n"
                "    except:\n"
                "        return 0\n"
            )
        },
        "fix one add one",
    )
    assert _check(repo, base, head) == 1


def test_allow_comment_with_reason_waives_the_rule(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/guard.py": "VALUE = 1\n"})
    head = _commit(
        repo,
        {
            "pkg/guard.py": (
                "def boundary():\n"
                "    try:\n"
                "        return 1\n"
                "    except:  # health: allow BARE_EXCEPT -- boundary logs at exit\n"
                "        return 0\n"
            )
        },
    )
    assert _check(repo, base, head) == 0


def test_allow_comment_without_a_reason_does_not_waive(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/guard.py": "VALUE = 1\n"})
    head = _commit(
        repo,
        {
            "pkg/guard.py": (
                "def boundary():\n"
                "    try:\n"
                "        return 1\n"
                "    except:  # health: allow BARE_EXCEPT\n"
                "        return 0\n"
            )
        },
    )
    assert _check(repo, base, head) == 1


def test_unparseable_head_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    head = _commit(repo, {"pkg/mod.py": "def broken(:\n    pass\n"})
    assert _check(repo, base, head) == 1


def test_enforcement_is_read_from_main_not_the_branch(tmp_path, capsys):
    repo = _repo(tmp_path)
    base = _commit(
        repo,
        {
            "scripts/code_health/config.py": 'ENFORCEMENT = "off"\n',
            "pkg/mod.py": "VALUE = 1\n",
        },
        "main policy",
    )
    _git(repo, "checkout", "-b", "feature")
    head = _commit(
        repo,
        {
            "scripts/code_health/config.py": 'ENFORCEMENT = "blocking"\n',
            "pkg/mod.py": _big(lines=310),
        },
        "feature work",
    )
    assert _check(repo, base, head) == 0, "main says off; the branch cannot enable its own check"
    assert "enforcement=off source=main" in capsys.readouterr().out
    assert _check(repo, base, head, "--enforcement-ref", "feature") == 1


def test_worktree_fallback_is_reported_and_strict_mode_fails(tmp_path, capsys):
    repo = _repo(tmp_path)
    base = _commit(
        repo,
        {
            "scripts/code_health/config.py": 'ENFORCEMENT = "blocking"\n',
            "pkg/mod.py": "VALUE = 1\n",
        },
    )
    _git(repo, "branch", "-m", "feature")  # no main anywhere
    head = _commit(repo, {"pkg/mod.py": "VALUE = 2\n"})
    assert _check(repo, base, head) == 0
    captured = capsys.readouterr()
    assert "source=worktree-fallback" in captured.out
    assert "main is unavailable" in captured.err
    assert _check(repo, base, head, "--strict-enforcement") == 2


def test_compare_direct_per_unit_caps_and_copy(tmp_path):
    base_files = {"pkg/a.py": _big(lines=350)}
    head_files = {"pkg/a.py": _big(lines=350), "pkg/b.py": _big(name="clone", lines=350)}
    base = measure_many(base_files)
    head = measure_many(head_files)
    findings = compare(
        base, head, [Change("M", "pkg/a.py", "pkg/a.py"), Change("A", None, "pkg/b.py")]
    )
    assert [finding.scope for finding in findings] == ["clone"]
    assert findings[0].rule == "FUNC_LINES"


def test_mutable_default_argument_is_flagged(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    head = _commit(
        repo,
        {
            "pkg/mod.py": (
                "def append(items=[]):\n"
                "    items.append(1)\n"
                "    return items\n"
            )
        },
    )
    assert _check(repo, base, head) == 1


def test_deep_nesting_is_flagged(tmp_path):
    repo = _repo(tmp_path)
    lines = ["def deep(value):"]
    indent = "    "
    for _ in range(7):
        lines.append(f"{indent}if value:")
        indent += "    "
    lines.append(f"{indent}return 1")
    lines.append("    return 0")
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    head = _commit(repo, {"pkg/mod.py": "VALUE = 1\n", "pkg/deep.py": "\n".join(lines) + "\n"})
    assert _check(repo, base, head) == 1


def test_file_line_cap_applies_to_a_new_file(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, {"pkg/mod.py": "VALUE = 1\n"})
    head = _commit(repo, {"pkg/huge.py": "x = 1\n" * 2001})
    assert _check(repo, base, head) == 1


def test_advisory_enforcement_reports_but_does_not_fail(tmp_path, capsys):
    repo = _repo(tmp_path)
    base = _commit(
        repo,
        {
            "scripts/code_health/config.py": 'ENFORCEMENT = "advisory"\n',
            "pkg/mod.py": "VALUE = 1\n",
        },
    )
    head = _commit(repo, {"pkg/mod.py": _big(lines=310)})
    assert _check(repo, base, head) == 0
    output = capsys.readouterr().out
    assert "enforcement=advisory" in output
    assert "not failing on the above" in output


def test_parse_enforcement_defaults_to_blocking():
    assert parse_enforcement('ENFORCEMENT = "advisory"\n') == "advisory"
    assert parse_enforcement('ENFORCEMENT = "off"\nENFORCEMENT = "blocking"\n') == "blocking"
    assert parse_enforcement('ENFORCEMENT = "unknown"\n') == "blocking"
    assert parse_enforcement("this is not python") == "blocking"
    assert set(ENFORCEMENT_MODES) == {"blocking", "advisory", "off"}
