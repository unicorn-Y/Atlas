"""Windows subprocess compatibility helpers.

Source: upstream agent@1bddac5b8c (MIT).

* ``["npm", ...]`` — on Windows ``npm`` is ``npm.cmd``, a batch shim; ``Popen`` fails
  with WinError 193 because CreateProcessW cannot run a ``.cmd`` by bare name. Resolve
  through ``shutil.which`` (PATHEXT-aware) so the full path routes it through cmd.exe.
* ``start_new_session=True`` — POSIX ``os.setsid()`` detach; silently ignored on
  Windows, whose equivalent is the ``CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW``
  creation-flags bundle (plus ``CREATE_BREAKAWAY_FROM_JOB`` for job-contained parents).
* ``shlex.split`` treats every backslash as an escape, mangling Windows paths, so the
  Windows command-line splitter delegates to ``CommandLineToArgvW`` — the parser
  CreateProcess's children see.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

log = logging.getLogger(__name__)

__all__ = [
    "IS_WINDOWS",
    "no_prompt_git_kwargs",
    "resolve_node_command",
    "split_command_line",
    "suppress_platform_ver_console",
    "windows_detach_flags",
    "windows_detach_flags_without_breakaway",
    "windows_detach_popen_kwargs",
    "windows_hide_flags",
]

IS_WINDOWS = sys.platform == "win32"


def split_command_line(line: str) -> list[str]:
    """Split a user-supplied command line into tokens, Windows-safely.

    On POSIX this is exactly :func:`shlex.split`. On Windows it uses
    ``CommandLineToArgvW`` so backslashes in ``C:\\Users\\me\\out.txt`` stay literal and
    quoting matches what the spawned program will parse. ``shlex.split`` (posix) would
    turn that path into ``C:Usersmeout.txt`` silently — a wrong path that then
    "succeeds" against a mangled relative filename.
    """
    if not IS_WINDOWS:
        return shlex.split(line)
    if line is None:
        raise ValueError("command line must be a string")
    if not line.strip():
        return []
    return _split_windows_command_line(line)


def _split_windows_command_line(line: str) -> list[str]:
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    argument_count = ctypes.c_int(0)
    argv = shell32.CommandLineToArgvW(line, ctypes.byref(argument_count))
    if not argv:
        raise ValueError(f"CommandLineToArgvW could not parse the command line: {line!r}")
    try:
        return [argv[index] for index in range(argument_count.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


def resolve_node_command(name: str | Sequence[str], argv: Sequence[str] = ()) -> list[str]:
    """Resolve a Node-ecosystem command name to an absolute-path argv.

    Call with ``("npm", ["--version"])`` or ``(["npm", "--version"])``. On Windows these
    tools ship as ``.cmd`` batch shims that CreateProcessW will not execute by bare name;
    ``shutil.which`` resolves through ``PATHEXT`` to a fully-qualified path whose
    extension routes it through ``cmd.exe /c``.
    """
    if isinstance(name, str):
        command_name = name
        rest = [str(item) for item in argv]
    else:
        sequence = [str(item) for item in name]
        if not sequence:
            raise ValueError("resolve_node_command needs a command name")
        command_name = sequence[0]
        rest = sequence[1:]
    if not command_name:
        raise ValueError("resolve_node_command needs a non-empty command name")
    resolved = shutil.which(command_name)
    if resolved is None and IS_WINDOWS and Path(command_name).suffix == "":
        # Explicit PATHEXT shims, for a PATH whose PATHEXT omits .CMD (rare, but cheap).
        for extension in (".cmd", ".exe", ".bat"):
            resolved = shutil.which(command_name + extension)
            if resolved:
                break
    return [resolved or command_name, *rest]


# Win32 creation flags, defined here because CREATE_NO_WINDOW / DETACHED_PROCESS are not
# guaranteed to exist on every stdlib build. DETACHED_PROCESS is intentionally absent: a
# console-less child makes every console-subsystem descendant allocate a visible console
# (console flash), while CREATE_NO_WINDOW gives the child a hidden console descendants
# inherit. CREATE_BREAKAWAY_FROM_JOB escapes an Electron/Tauri job object that would
# otherwise tear the "detached" child down with its parent.
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def windows_detach_flags() -> int:
    """Creation flags detaching a child from the parent console group; 0 elsewhere.

    Pair with the default ``start_new_session=False`` (POSIX uses
    ``start_new_session=True``). A job that forbids breakaway yields PermissionError
    from Popen — callers catch OSError and fall back to
    :func:`windows_detach_flags_without_breakaway`.
    """
    if not IS_WINDOWS:
        return 0
    return _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW | _CREATE_BREAKAWAY_FROM_JOB


def windows_detach_flags_without_breakaway() -> int:
    """:func:`windows_detach_flags` minus ``CREATE_BREAKAWAY_FROM_JOB``; 0 elsewhere."""
    if not IS_WINDOWS:
        return 0
    return _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW


def windows_hide_flags() -> int:
    """Hide a short-lived synchronous child's console without detaching it; 0 elsewhere.

    For version probes and other helpers whose stdio is inherited: no flash, but the
    child stays in the parent's process group and job so Ctrl+C and job teardown still
    propagate.
    """
    return _CREATE_NO_WINDOW if IS_WINDOWS else 0


def windows_detach_popen_kwargs() -> dict:
    """Popen kwargs detaching a child on Windows, or ``start_new_session=True`` on POSIX.

    Bare ``start_new_session=True`` is accepted but has no effect on Windows: the child
    stays attached to the parent console and dies when it closes.
    """
    if IS_WINDOWS:
        return {"creationflags": windows_detach_flags()}
    return {"start_new_session": True}


def no_prompt_git_kwargs(env: Mapping[str, str] | None = None) -> dict:
    """``subprocess.run`` kwargs for network git calls that must never prompt.

    ``GIT_TERMINAL_PROMPT=0`` and ``GCM_INTERACTIVE=never`` stop git and Git Credential
    Manager from asking on the inherited terminal; a configured askpass helper is
    preserved, while an absent one is pointed at the null device so it fails instead of
    blocking. ``stdin`` is the null device for the same reason; Windows also hides the
    per-spawn console.
    """
    merged = dict(os.environ if env is None else env)
    merged["GIT_TERMINAL_PROMPT"] = "0"
    merged["GCM_INTERACTIVE"] = "never"
    merged.setdefault("GIT_ASKPASS", os.devnull)
    merged.setdefault("SSH_ASKPASS", os.devnull)
    merged.setdefault("SSH_ASKPASS_REQUIRE", "never")
    return {
        "stdin": subprocess.DEVNULL,
        "env": merged,
        "creationflags": windows_hide_flags(),
    }


def suppress_platform_ver_console() -> None:
    """Stub ``platform._syscmd_ver`` on Windows so it never flashes a console.

    ``platform.win32_ver()`` shells out ``cmd /c ver`` without CREATE_NO_WINDOW, so a
    windowless parent flashes a cmd window whenever a dependency touches
    ``platform.uname()`` at import. With the stub, ``win32_ver()`` takes its documented
    fallback to ``sys.getwindowsversion()`` — same data, in-process. No-op elsewhere.
    """
    if not IS_WINDOWS:
        return
    try:
        import platform

        if hasattr(platform, "_syscmd_ver"):
            def _quiet_syscmd_ver(system="", release="", version="",
                                  supported_platforms=("win32", "win16", "dos")):
                return system, release, version

            platform._syscmd_ver = _quiet_syscmd_ver
    except Exception:  # noqa: BLE001 - purely cosmetic hardening must never break startup
        log.debug("platform console suppression failed", exc_info=True)
