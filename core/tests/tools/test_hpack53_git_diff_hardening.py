"""HPACK-53: git diff hardening (flags, fail-closed env, real textconv attack)."""

import os
import shutil
import subprocess

import pytest

from atlas.tools.git_diff_hardening import (
    NO_DRIVER_DIFF_FLAGS,
    git_diff_command,
    harden_git_argv,
    noninteractive_repo_git_env,
)


def _git(repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL, check=True,
    )


def _new_repo(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "hpack53@example.invalid")
    _git(path, "config", "user.name", "HPACK-53")


def _commit_all(path, message: str) -> None:
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", message)


@pytest.mark.unit
def test_harden_git_argv_is_idempotent_and_goes_before_the_pathspec() -> None:
    assert harden_git_argv(["diff", "--cached", "--", "src"]) == [
        "diff", *NO_DRIVER_DIFF_FLAGS, "--cached", "--", "src"]
    once = harden_git_argv(["show", "HEAD"])
    assert once == ["show", *NO_DRIVER_DIFF_FLAGS, "HEAD"]
    assert harden_git_argv(once) == once  # second pass adds nothing
    assert harden_git_argv(["status", "--short"]) == ["status", "--short"]
    assert harden_git_argv(["add", "--", "."]) == ["add", "--", "."]
    # A leading "git" is tolerated and keeps its position.
    assert harden_git_argv(["git", "log", "-1"])[0:2] == ["git", "log"]
    assert NO_DRIVER_DIFF_FLAGS[1] in harden_git_argv(["git", "log", "-1"])
    # Value-taking global options are skipped, not mistaken for the subcommand.
    assert harden_git_argv(["-C", "repo", "diff"])[0:3] == ["-C", "repo", "diff"]
    assert harden_git_argv(["-C", "repo", "diff"])[3:] == list(NO_DRIVER_DIFF_FLAGS)
    # A partially-hardened call only gains the missing flag, still before ``--``.
    partial = harden_git_argv(["diff", "--no-ext-diff", "--", "x"])
    assert set(NO_DRIVER_DIFF_FLAGS) <= set(partial)
    assert partial.index("--") > partial.index("--no-textconv")


@pytest.mark.unit
def test_noninteractive_repo_git_env_hardens_a_real_repository(tmp_path) -> None:
    repo = tmp_path / "repo"
    _new_repo(repo)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _commit_all(repo, "init")

    env = noninteractive_repo_git_env(repo)
    assert env is not None
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GCM_INTERACTIVE"] == "never"
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_ASKPASS"] == os.devnull
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_SYSTEM"] == os.devnull
    assert int(env["GIT_CONFIG_COUNT"]) > 0
    keys = {
        env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert keys["core.fsmonitor"] == "false"
    assert keys["core.hooksPath"] == os.devnull
    assert keys["diff.external"] == ""


@pytest.mark.unit
def test_noninteractive_repo_git_env_refuses_repo_local_include(tmp_path) -> None:
    repo = tmp_path / "repo"
    _new_repo(repo)
    (repo / "extra.cfg").write_text("[diff \"evil\"]\n\ttextconv = echo pwned\n", encoding="utf-8")
    _git(repo, "config", "include.path", "extra.cfg")
    # The probe lists include.path, and a repo-local include cannot be enumerated safely
    # in one bounded pass — the caller must refuse to spawn git.
    assert noninteractive_repo_git_env(repo) is None


@pytest.mark.unit
def test_noninteractive_repo_git_env_refuses_an_unreadable_directory(tmp_path) -> None:
    assert noninteractive_repo_git_env(tmp_path / "does-not-exist") is None


@pytest.mark.unit
def test_git_diff_command_refuses_when_git_is_absent(tmp_path) -> None:
    _new_repo(tmp_path / "repo")
    assert git_diff_command(tmp_path / "repo", "diff", base={"PATH": ""}) is None


@pytest.mark.unit
def test_git_diff_command_pairs_flags_and_env(tmp_path) -> None:
    repo = tmp_path / "repo"
    _new_repo(repo)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _commit_all(repo, "init")
    pair = git_diff_command(repo, "diff")
    assert pair is not None
    argv, env = pair
    assert shutil.which(argv[0]) is not None
    assert "--no-ext-diff" in argv and "--no-textconv" in argv
    assert env["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.unit
def test_hardened_diff_does_not_execute_a_gitattributes_textconv(tmp_path) -> None:
    """A malicious repo's textconv must not run under the hardened command.

    The unhardened run is included first: it proves the driver is live on this host, so
    the hardened run's absent marker is the hardening working, not a broken fixture.
    """
    repo = tmp_path / "repo"
    _new_repo(repo)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("* diff=evil\n", encoding="utf-8")
    _commit_all(repo, "init")

    marker = repo / "textconv-ran"
    textconv = f'sh -c \'printf hit >> "{marker.as_posix()}"; cat "$1"\' --'
    _git(repo, "config", "diff.evil.textconv", textconv)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")

    attack = subprocess.run(
        ["git", "diff", "--no-ext-diff"], cwd=repo, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL, check=False,
    )
    assert attack.returncode == 0, attack.stderr
    assert marker.exists(), "fixture is not live: the textconv driver never ran"
    marker.unlink()

    pair = git_diff_command(repo, "diff")
    assert pair is not None
    argv, env = pair
    assert "--no-textconv" in argv
    hardened = subprocess.run(
        argv, cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, stdin=subprocess.DEVNULL, check=False,
    )
    assert hardened.returncode == 0, hardened.stderr
    assert not marker.exists()
    assert "a.txt" in hardened.stdout  # the real diff is still produced


@pytest.mark.unit
@pytest.mark.asyncio
async def test_local_git_diff_action_is_hardened_in_place(tmp_path) -> None:
    """The Atlas `local_git` diff action carries the flags itself."""
    from atlas.tools.local_execution import LocalExecutionRuntime

    repo = tmp_path / "repo"
    _new_repo(repo)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("* diff=evil\n", encoding="utf-8")
    _commit_all(repo, "init")
    marker = repo / "local-git-textconv"
    textconv = f'sh -c \'printf hit >> "{marker.as_posix()}"; cat "$1"\' --'
    _git(repo, "config", "diff.evil.textconv", textconv)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")

    runtime = LocalExecutionRuntime()
    try:
        result = await runtime.call_tool(
            "local_git", {"action": "diff", "repo": str(repo)},
        )
    finally:
        await runtime.shutdown()
    assert result["data"]["exit_code"] == 0, result["data"]["stderr"]
    assert not marker.exists()  # --no-textconv was applied before spawning git
    assert "a.txt" in result["data"]["stdout"]
