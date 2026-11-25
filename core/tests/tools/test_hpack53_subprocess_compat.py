"""HPACK-53: Windows subprocess compatibility helpers (real Win32 calls / real npm)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from atlas.tools.subprocess_compat import (
    IS_WINDOWS,
    no_prompt_git_kwargs,
    resolve_node_command,
    split_command_line,
    suppress_platform_ver_console,
    windows_detach_flags,
    windows_detach_flags_without_breakaway,
    windows_detach_popen_kwargs,
    windows_hide_flags,
)


@pytest.mark.unit
@pytest.mark.skipif(not IS_WINDOWS, reason="CommandLineToArgvW is Windows-only")
def test_split_command_line_uses_win32_argv_rules_and_keeps_backslashes() -> None:
    tokens = split_command_line(r'"C:\Program Files\App\app.exe" --out C:\temp\out.txt "a b"')
    assert tokens == ["C:\\Program Files\\App\\app.exe", "--out", "C:\\temp\\out.txt", "a b"]
    assert split_command_line("") == []
    assert split_command_line("   ") == []
    # shlex.split would have mangled the path; the Win32 parser must not.
    assert "C:tempout.txt" not in " ".join(tokens)


@pytest.mark.unit
@pytest.mark.skipif(IS_WINDOWS, reason="POSIX shlex branch")
def test_split_command_line_uses_shlex_on_posix() -> None:
    assert split_command_line("echo 'a b' \"c d\"") == ["echo", "a b", "c d"]
    assert split_command_line("a\\ b") == ["a b"]


@pytest.mark.unit
def test_resolve_node_command_returns_an_executable_and_it_runs() -> None:
    if shutil.which("npm") is None:
        pytest.skip("npm is not installed on this host")
    resolved = resolve_node_command(["npm", "--version"])
    assert len(resolved) == 2 and resolved[1] == "--version"
    assert Path(resolved[0]).is_file(), resolved
    completed = subprocess.run(resolved, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip()


@pytest.mark.unit
def test_windows_detach_flags_bundle() -> None:
    flags = windows_detach_flags()
    without = windows_detach_flags_without_breakaway()
    hide = windows_hide_flags()
    if IS_WINDOWS:
        new_process_group, no_window, breakaway = 0x00000200, 0x08000000, 0x01000000
        assert flags == new_process_group | no_window | breakaway
        assert without == new_process_group | no_window
        assert flags & breakaway and not without & breakaway
        assert hide == no_window  # inherited stdio keeps the process group
        assert windows_detach_popen_kwargs() == {"creationflags": flags}
    else:
        assert flags == 0 and without == 0 and hide == 0
        assert windows_detach_popen_kwargs() == {"start_new_session": True}


@pytest.mark.unit
def test_no_prompt_git_kwargs_disable_prompts_without_losing_helpers() -> None:
    configured = {"GIT_ASKPASS": "/custom/askpass", "PATH": os.environ.get("PATH", "")}
    kwargs = no_prompt_git_kwargs(configured)
    env = kwargs["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GCM_INTERACTIVE"] == "never"
    assert env["GIT_ASKPASS"] == "/custom/askpass"  # a non-interactive helper survives
    assert env["SSH_ASKPASS"] == os.devnull
    assert env["SSH_ASKPASS_REQUIRE"] == "never"
    assert kwargs["stdin"] is subprocess.DEVNULL
    # Windows hides the per-spawn console; POSIX adds no creation flags.
    assert kwargs["creationflags"] == windows_hide_flags()


@pytest.mark.unit
@pytest.mark.skipif(not IS_WINDOWS, reason="platform._syscmd_ver exists only on Windows")
def test_suppress_platform_ver_console_stubs_the_subprocess_probe() -> None:
    import platform

    original = getattr(platform, "_syscmd_ver", None)
    try:
        suppress_platform_ver_console()
        # The stub answers in-process (no ``cmd /c ver`` child) with empty values, which
        # makes platform.win32_ver() use its documented getwindowsversion() fallback.
        assert platform._syscmd_ver("ignored", "", "") == ("ignored", "", "")
        release, version, csd, ptype = platform.win32_ver()
        assert isinstance(release, str) and isinstance(ptype, str)
    finally:
        if original is not None:
            platform._syscmd_ver = original
