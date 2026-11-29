"""Whitelisted application launch for Computer Use.

``open_application`` starts a desktop application without ever handing a
string to a shell.  The implementation is the safe equivalent of
``ShellExecute`` / ``Start-Process``:

* only executables on an explicit allowlist can be started, and an explicit
  path must resolve to one of the allowlisted canonical executables;
* arguments are validated individually -- URL/shell protocol schemes
  (``https:``, ``ms-settings:``, ``shell:``, ``file:`` ...), shell
  metacharacters and UNC paths are refused;
* the process is created with ``subprocess.Popen(..., shell=False)`` from an
  argv list, so no command string is interpreted by ``cmd.exe`` or PowerShell;
* the result reports the launched pid and, when it appears within the short
  settle window, the matching window record.

The module is injectable (``which``, ``launcher``, ``window_resolver``, clock
and sleep) so tests exercise the allowlist and failure paths without starting
real applications or requiring Windows.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import (
    CUA_APP_LAUNCH_DENIED,
    CUA_APP_LAUNCH_FAILED,
    CUA_REQUIRES_WINDOWS,
    CuaError,
)

#: Built-in application allowlist.  Keys are stable names; values are the only
#: executable basenames that may be resolved for that application.  Shells and
#: script hosts are deliberately absent: Computer Use never opens a terminal.
DEFAULT_ALLOWED_APPLICATIONS: dict[str, tuple[str, ...]] = {
    "notepad": ("notepad.exe",),
    "calculator": ("calc.exe",),
    "paint": ("mspaint.exe",),
    "wordpad": ("write.exe", "wordpad.exe"),
    "charmap": ("charmap.exe",),
    "taskmgr": ("taskmgr.exe",),
    "magnifier": ("magnify.exe",),
    "on-screen-keyboard": ("osk.exe",),
}

#: Executables that are explicitly never launchable, even if an operator adds
#: them to the extra allowlist.  Opening these is opening an arbitrary shell.
BLOCKED_EXECUTABLES = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "wsl.exe",
        "bash.exe",
        "sh.exe",
    }
)

_SAFE_EXE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.exe$", re.IGNORECASE)
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_FLAG_RE = re.compile(r"^--[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_SHELL_META_RE = re.compile(r"[&|;<>`$\x00-\x1f]")

MAX_ARGS = 16
MAX_ARG_CHARS = 1024


def _default_which(name: str) -> str | None:
    return shutil.which(name)


@dataclass
class ApplicationLaunchPolicy:
    """Resolved allowlist and sandbox rules for :func:`open_application`.

    ``extra_allowed`` maps an application name to one absolute ``.exe`` path.
    It is an operator extension of the built-in allowlist, not a bypass: the
    basename must be a safe executable name and cannot be a known shell.
    ``allowed_arg_roots`` limits file arguments (defaults to the user's home,
    temp, cwd and ``DATA_ROOT`` when importable).
    """

    platform: str | None = None
    allowed: Mapping[str, Sequence[str]] | None = None
    extra_allowed: Mapping[str, str] | None = None
    allowed_arg_roots: Iterable[str | os.PathLike[str]] | None = None
    which: Callable[[str], str | None] = _default_which

    def __post_init__(self) -> None:
        if self.platform is None:
            self.platform = os.name
        # Accept the common spellings callers use for the win32 platform.
        if str(self.platform).lower() in {"win32", "windows"}:
            self.platform = "nt"
        else:
            self.platform = str(self.platform).lower()
        applications: dict[str, tuple[str, ...]] = {
            str(name).strip().lower(): tuple(str(item) for item in executables)
            for name, executables in (
                self.allowed or DEFAULT_ALLOWED_APPLICATIONS
            ).items()
        }
        roots = (
            self.allowed_arg_roots
            if self.allowed_arg_roots is not None
            else _default_arg_roots()
        )
        resolved_roots: list[Path] = []
        for root in roots:
            try:
                resolved_roots.append(Path(root).expanduser().resolve())
            except (OSError, RuntimeError):
                continue
        self._applications = applications
        self._arg_roots = resolved_roots
        self._extra = dict(self.extra_allowed or {})

    def allowlist(self) -> dict[str, list[str]]:
        return {name: list(executables) for name, executables in self._applications.items()}

    # -- executable resolution -------------------------------------------
    def resolve_executable(
        self, application: str | None, executable: str | None
    ) -> tuple[str, str]:
        """Return ``(application_name, absolute_executable)``.

        Raises ``CUA_APP_LAUNCH_DENIED`` when the application or executable is
        not allowlisted, is a shell, or is not installed at a canonical path.
        """
        name = str(application or "").strip().lower()
        requested = str(executable or "").strip()
        if requested:
            base = Path(requested).name.lower()
            if not name:
                name = Path(base).stem
            if ":" in requested and not _DRIVE_PATH_RE.match(requested):
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    "Executable paths must not contain a URL scheme.",
                    details={"executable": requested},
                )
        else:
            base = ""
        if not name:
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                "open_application requires an application name or executable.",
            )
        if name not in self._applications:
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                f"Application {name!r} is not allowlisted.",
                details={"application": name, "allowlist": sorted(self._applications)},
            )
        allowed_basenames = {item.lower() for item in self._applications[name]}
        candidates = self._candidate_paths(name, allowed_basenames)
        if requested:
            try:
                requested_path = Path(requested).expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    f"Executable path could not be resolved: {exc}",
                ) from exc
            if requested_path.name.lower() not in allowed_basenames:
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    f"Executable {requested_path.name!r} is not allowed for "
                    f"application {name!r}.",
                    details={"application": name, "executable": str(requested_path)},
                )
            if not any(_same_path(requested_path, candidate) for candidate in candidates):
                extra = self._extra.get(name)
                if extra is None or not _same_path(requested_path, Path(extra)):
                    raise CuaError(
                        CUA_APP_LAUNCH_DENIED,
                        "The requested executable is not an allowlisted canonical "
                        "installation path.",
                        details={
                            "application": name,
                            "executable": str(requested_path),
                            "candidates": [str(item) for item in candidates],
                        },
                    )
            return name, str(requested_path)
        if not candidates:
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                f"Application {name!r} is allowlisted but its executable was not "
                "found in the canonical Windows locations.",
                details={"application": name, "executables": sorted(allowed_basenames)},
            )
        return name, str(candidates[0])

    def _candidate_paths(self, name: str, basenames: set[str]) -> list[Path]:
        candidates: list[Path] = []
        extra = self._extra.get(name)
        if extra:
            extra_path = Path(extra).expanduser()
            if (
                extra_path.suffix.lower() == ".exe"
                and extra_path.name.lower() in basenames
                and extra_path.name.lower() not in BLOCKED_EXECUTABLES
            ):
                try:
                    candidates.append(extra_path.resolve())
                except (OSError, RuntimeError):  # noqa: S110 - skip an unusable extra
                    pass
        for basename in sorted(basenames):
            if basename in BLOCKED_EXECUTABLES:
                continue
            found = self.which(basename)
            if found:
                candidates.append(Path(found).expanduser().resolve())
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if system_root and self.platform == "nt":
            for folder in (Path(system_root) / "System32", Path(system_root)):
                for basename in sorted(basenames):
                    if basename in BLOCKED_EXECUTABLES:
                        continue
                    candidate = folder / basename
                    if candidate.is_file():
                        candidates.append(candidate.resolve())
        unique: list[Path] = []
        for candidate in candidates:
            if not any(_same_path(candidate, existing) for existing in unique):
                unique.append(candidate)
        return unique

    # -- argument validation ----------------------------------------------
    def validate_args(self, args: Iterable[str] | None) -> list[str]:
        if args is None:
            return []
        if isinstance(args, (str, bytes)):
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                "Arguments must be an array of strings, never a shell command line.",
            )
        values = list(args)
        if len(values) > MAX_ARGS:
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                f"At most {MAX_ARGS} launch arguments are allowed.",
                details={"count": len(values)},
            )
        cleaned: list[str] = []
        for value in values:
            argument = str(value)
            if not argument or len(argument) > MAX_ARG_CHARS:
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    f"Each launch argument must be 1..{MAX_ARG_CHARS} characters.",
                )
            if _SHELL_META_RE.search(argument):
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    "Launch arguments must not contain shell metacharacters.",
                    details={"argument": argument},
                )
            if _SCHEME_RE.match(argument) and not _DRIVE_PATH_RE.match(argument):
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    "URL/shell protocol schemes are not allowed as launch arguments.",
                    details={"argument": argument},
                )
            if argument.startswith("\\\\") or argument.startswith("//"):
                raise CuaError(
                    CUA_APP_LAUNCH_DENIED,
                    "UNC paths are not allowed as launch arguments.",
                    details={"argument": argument},
                )
            if _FLAG_RE.match(argument):
                cleaned.append(argument)
                continue
            self._validate_file_argument(argument)
            cleaned.append(argument)
        return cleaned

    def _validate_file_argument(self, argument: str) -> None:
        candidate = Path(argument)
        if argument.startswith("--") or argument.startswith("/") or argument.startswith("-"):
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                "Only long ``--flag`` arguments are allowed; shell-style switches "
                "are refused.",
                details={"argument": argument},
            )
        try:
            resolved = candidate.expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                f"File argument could not be resolved: {exc}",
                details={"argument": argument},
            ) from exc
        if not any(_is_within(resolved, root) for root in self._arg_roots):
            raise CuaError(
                CUA_APP_LAUNCH_DENIED,
                "File arguments must stay inside an allowed data/home directory.",
                details={
                    "argument": argument,
                    "allowed_roots": [str(root) for root in self._arg_roots],
                },
            )


def _default_arg_roots() -> list[Path]:
    roots: list[Path] = []
    for value in (Path.home(), Path.cwd(), os.environ.get("TEMP")):
        if value:
            roots.append(Path(value))
    try:
        from atlas.config import DATA_ROOT

        roots.append(Path(DATA_ROOT))
    except Exception:  # noqa: BLE001, S110 - config is optional for standalone use
        pass
    return roots


def _same_path(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))
    except (OSError, RuntimeError):
        return False


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _default_launcher(executable: str, args: Sequence[str], cwd: str | None) -> Any:
    kwargs: dict[str, Any] = {
        "shell": False,
        "close_fds": True,
        "cwd": cwd,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen([executable, *args], **kwargs)


def open_application(
    application: str | None = None,
    *,
    executable: str | None = None,
    args: Iterable[str] | None = None,
    policy: ApplicationLaunchPolicy | None = None,
    guard: Callable[[], None] | None = None,
    launcher: Callable[[str, Sequence[str], str | None], Any] | None = None,
    window_resolver: Callable[[int], list[dict[str, Any]]] | None = None,
    focus_window: Callable[[int], Any] | None = None,
    activate: bool = False,
    new_instance: bool = False,
    urls: Iterable[str] | None = None,
    wait_seconds: float = 2.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Launch one allowlisted application and return its pid/window evidence.

    ``window_resolver(pid)`` is usually ``WindowsCuaDriver.list_windows``.  A
    missing window is reported as ``window_found: false`` (the process was
    still launched); a launcher failure raises ``CUA_APP_LAUNCH_FAILED`` and a
    policy violation raises ``CUA_APP_LAUNCH_DENIED``.

    ``activate`` focuses the resolved window through ``focus_window`` and
    reports ``activated``; ``new_instance`` documents that this launches a
    separate process (the historical behaviour); ``urls`` is refused because
    handing a URL to the OS opener is a shell-adjacent escape hatch -- callers
    must navigate inside the application instead.
    """
    if urls:
        raise CuaError(
            CUA_APP_LAUNCH_DENIED,
            "Launching with urls is not allowlisted; open the application and "
            "navigate inside it with Computer Use input instead.",
            details={"urls": [str(item) for item in list(urls)[:8]]},
        )
    resolved_policy = policy or ApplicationLaunchPolicy()
    if resolved_policy.platform != "nt":
        raise CuaError(
            CUA_REQUIRES_WINDOWS,
            "Opening desktop applications requires the active Windows session.",
            details={"platform": resolved_policy.platform},
        )
    if guard is not None:
        guard()
    name, resolved_executable = resolved_policy.resolve_executable(
        application, executable
    )
    validated_args = resolved_policy.validate_args(args)
    if guard is not None:
        guard()

    start = clock()
    launch_method = "create_process"
    try:
        started = (launcher or _default_launcher)(
            resolved_executable, validated_args, cwd
        )
    except CuaError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise CuaError(
            CUA_APP_LAUNCH_FAILED,
            f"Launching {name!r} failed: {exc}",
            details={"application": name, "executable": resolved_executable},
        ) from exc
    if started is None:
        raise CuaError(
            CUA_APP_LAUNCH_FAILED,
            f"Launching {name!r} returned no process handle.",
            details={"application": name, "executable": resolved_executable},
        )
    pid = _launch_pid(started)
    if pid is None or pid <= 0:
        raise CuaError(
            CUA_APP_LAUNCH_FAILED,
            f"Launching {name!r} returned no valid pid.",
            details={"application": name, "executable": resolved_executable},
        )
    if guard is not None:
        guard()

    windows: list[dict[str, Any]] = []
    window: dict[str, Any] | None = None
    deadline = start + max(0.0, float(wait_seconds))
    while window_resolver is not None:
        if guard is not None:
            guard()
        try:
            found = list(window_resolver(pid) or [])
        except (OSError, RuntimeError, ValueError):
            found = []
        windows = [dict(item) for item in found if _window_matches(item, pid)]
        if windows:
            window = max(
                windows,
                key=lambda item: int(
                    (item.get("bounds") or {}).get("width", 0)
                )
                * int((item.get("bounds") or {}).get("height", 0)),
            )
            break
        if clock() >= deadline or wait_seconds <= 0:
            break
        sleep(0.1)

    activated = False
    focus_error = ""
    if activate and window is not None:
        if focus_window is None:
            focus_error = "No focus delegate is available for this driver."
        else:
            try:
                if guard is not None:
                    guard()
                focus_window(int(window.get("window_id") or 0))
                activated = True
            except (OSError, RuntimeError, ValueError, CuaError) as exc:
                focus_error = str(getattr(exc, "message", exc))
    return {
        "action": "open_application",
        "application": name,
        "executable": resolved_executable,
        "args": validated_args,
        "pid": pid,
        "window": window,
        "windows": windows,
        "window_found": window is not None,
        "launch_method": launch_method,
        "new_instance": bool(new_instance),
        "activate_requested": bool(activate),
        "activated": activated,
        "focus_error": focus_error,
        "waited_seconds": round(max(0.0, clock() - start), 3),
    }


def _launch_pid(started: Any) -> int | None:
    if isinstance(started, int):
        return started
    value = getattr(started, "pid", None)
    if value is not None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if isinstance(started, Mapping):
        raw = started.get("pid")
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
    return None


def _window_matches(window: Any, pid: int) -> bool:
    if not isinstance(window, Mapping):
        return False
    try:
        return int(window.get("pid") or 0) == pid
    except (TypeError, ValueError):
        return False


def open_application_capabilities(
    policy: ApplicationLaunchPolicy | None = None,
) -> dict[str, Any]:
    resolved = policy or ApplicationLaunchPolicy()
    return {
        "supported": resolved.platform == "nt",
        "platform": resolved.platform,
        "allowlist": resolved.allowlist(),
        "blocked_executables": sorted(BLOCKED_EXECUTABLES),
        "launch_method": "create_process",
        "shell": False,
        "blocked_argument_schemes": [
            "http:",
            "https:",
            "file:",
            "shell:",
            "ms-settings:",
            "javascript:",
            "data:",
        ],
        "max_args": MAX_ARGS,
        "arg_roots": [str(root) for root in resolved._arg_roots],
    }


__all__ = [
    "ApplicationLaunchPolicy",
    "BLOCKED_EXECUTABLES",
    "DEFAULT_ALLOWED_APPLICATIONS",
    "MAX_ARGS",
    "open_application",
    "open_application_capabilities",
]
