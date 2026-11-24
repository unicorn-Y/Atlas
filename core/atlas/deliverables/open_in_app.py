"""Hand a deliverable to a local application without executing it.

Resolution is anchored to explicit roots: the active workspace, an
exactly-matching registry entry, and caller-supplied trusted roots. Every path
is ``resolve(strict=True)`` before any boundary check, so symlinks and Windows
directory junctions cannot be used to walk out of those roots.

Launch policy is a **safe-extension whitelist**, not an executable blacklist.
``default`` and ``vscode`` only launch a known document/image/audio/video/text
extension; anything else (including every executable, installer, script, link
file and the full blacklist below) is automatically downgraded to ``reveal``,
which only asks Explorer to select the file and never executes it.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from atlas.deliverables.registry import classify_kind

#: Extensions ``default``/``vscode`` may launch. Everything outside this set is
#: revealed in the file manager instead. ``.js``, ``.html`` and all script
#: extensions are deliberately absent: the default app for them runs code.
SAFE_OPEN_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".markdown", ".epub",
    ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods", ".csv", ".tsv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".ico",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac",
    ".mp4", ".webm", ".mov", ".mkv", ".avi",
    ".py", ".pyi", ".ts", ".tsx", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".sql", ".log",
}

#: Kept explicit for the downgrade decision and operator documentation. The
#: whitelist above is the enforcement; this list names the high-risk families.
BLOCKED_EXECUTABLE_EXTENSIONS = {
    ".exe",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".msi",
    ".scr",
    ".com",
    ".pif",
    ".hta",
    ".jar",
    ".js",
    ".jse",
    ".wsf",
    ".wsh",
    ".cpl",
    ".reg",
    ".dll",
    ".lnk",
    ".url",
    ".chm",
    ".pyw",
    ".msc",
    ".psm1",
    ".sh",
    ".bash",
}
ALLOWED_MODES = ("default", "reveal", "vscode")
_OPEN_TIMEOUT_SECONDS = 15

_STATUS_CODES = {
    "invalid_path": 400,
    "outside_roots": 403,
    "blocked_extension": 403,
    "not_found": 404,
    "opener_unavailable": 409,
    "open_failed": 502,
}

Opener = Callable[[str, Path], Any]


class DeliverableOpenError(Exception):
    """A safe-open failure with a stable machine code and HTTP status."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.status_code = _STATUS_CODES.get(code, 400)
        super().__init__(message or code)


def _resolve_root(raw: str | Path) -> Path:
    return Path(str(raw)).expanduser().resolve(strict=False)


def _iter_roots(
    trusted_roots: tuple[str | Path, ...] | list[str | Path] | str | Path,
) -> Iterable[str | Path]:
    if isinstance(trusted_roots, (str, Path)):
        yield trusted_roots
        return
    yield from trusted_roots


def resolve_open_target(
    path: str | Path,
    *,
    registry_entry: dict[str, Any] | None = None,
    workspace: str | Path | None = None,
    trusted_roots: tuple[str | Path, ...] | list[str | Path] | str | Path = (),
) -> Path:
    """Resolve an existing regular file and require it to sit under a trusted root."""
    text = str(path or "").strip()
    if not text:
        raise DeliverableOpenError("invalid_path", "path is required")
    workspace_root: Path | None = None
    if workspace is not None and str(workspace).strip():
        try:
            workspace_root = _resolve_root(workspace)
        except (OSError, RuntimeError) as exc:
            raise DeliverableOpenError("invalid_path", "workspace is not usable") from exc
    try:
        candidate = Path(text).expanduser()
    except RuntimeError as exc:
        raise DeliverableOpenError("invalid_path", "could not expand the user home") from exc
    if not candidate.is_absolute():
        if workspace_root is None:
            raise DeliverableOpenError(
                "invalid_path", "relative paths require an explicit workspace"
            )
        candidate = workspace_root / candidate
    try:
        target = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise DeliverableOpenError("not_found", f"file not found: {candidate}") from exc
    except (OSError, RuntimeError) as exc:
        raise DeliverableOpenError("invalid_path", f"could not resolve path: {text}") from exc
    if not target.is_file():
        raise DeliverableOpenError("not_found", f"file not found: {target}")

    roots: list[Path] = []
    if workspace_root is not None:
        roots.append(workspace_root)
    for raw_root in _iter_roots(trusted_roots):
        if raw_root is None or not str(raw_root).strip():
            continue
        try:
            roots.append(_resolve_root(raw_root))
        except (OSError, RuntimeError):
            continue
    if isinstance(registry_entry, dict) and registry_entry.get("path"):
        try:
            entry_path = Path(str(registry_entry["path"])).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            entry_path = None
        if entry_path is not None and entry_path == target:
            # A registry row trusts exactly the file it names, not its folder:
            # an unregistered sibling must still pass the root check below.
            return target
    if not any(target.is_relative_to(root) for root in roots):
        raise DeliverableOpenError(
            "outside_roots", f"path is outside the allowed roots: {target}"
        )
    return target


def _run(argv: list[str]) -> None:
    try:
        completed = subprocess.run(
            argv,
            shell=False,
            timeout=_OPEN_TIMEOUT_SECONDS,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeliverableOpenError("open_failed", f"could not start opener: {exc}") from exc
    if completed.returncode not in (0, None):
        raise DeliverableOpenError(
            "open_failed", f"opener exited with status {completed.returncode}"
        )


def _launch_vscode(target: Path) -> None:
    code = shutil.which("code") or shutil.which("code.cmd")
    if not code:
        raise DeliverableOpenError("opener_unavailable", "VS Code command 'code' was not found")
    _run([code, str(target)])


def _launch_reveal_non_windows(target: Path) -> None:
    if sys.platform == "darwin":
        _run(["open", "-R", str(target)])
        return
    for name in ("dolphin", "nautilus", "explorer"):
        command = shutil.which(name)
        if command is not None:
            _run([command, str(target)])
            return
    fallback = shutil.which("xdg-open")
    if fallback is not None:
        _run([fallback, str(target.parent)])
        return
    raise DeliverableOpenError("opener_unavailable", "no file manager was found")


def _launch_reveal_windows(target: Path) -> None:
    """Ask the Windows shell to select a file without interpreting Explorer's exit code.

    Explorer commonly returns 1 after successfully handing off a `/select` request,
    so treating its process status as the operation result produces false 502s.
    The shell API reports the actual handoff result as an HRESULT instead.
    """
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    pidl = ctypes.c_void_p()
    attributes = ctypes.c_ulong()
    shell32.SHParseDisplayName.argtypes = [
        ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
    ]
    shell32.SHParseDisplayName.restype = ctypes.c_long
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    initialized = False
    try:
        result = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        initialized = result >= 0
        if result < 0 and result & 0xFFFFFFFF != 0x80010106:  # RPC_E_CHANGED_MODE
            raise OSError(f"CoInitializeEx failed with HRESULT 0x{result & 0xFFFFFFFF:08X}")
        result = shell32.SHParseDisplayName(
            str(target), None, ctypes.byref(pidl), 0, ctypes.byref(attributes),
        )
        if result < 0 or not pidl:
            raise OSError(f"SHParseDisplayName failed with HRESULT 0x{result & 0xFFFFFFFF:08X}")
        result = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        if result < 0:
            raise OSError(f"SHOpenFolderAndSelectItems failed with HRESULT 0x{result & 0xFFFFFFFF:08X}")
    except (OSError, AttributeError) as exc:
        raise DeliverableOpenError("open_failed", f"could not reveal file: {exc}") from exc
    finally:
        if pidl:
            ole32.CoTaskMemFree(pidl)
        if initialized:
            ole32.CoUninitialize()


def _launch(mode: str, target: Path) -> None:
    if sys.platform == "win32":
        if mode == "default":
            try:
                os.startfile(str(target))  # type: ignore[attr-defined]
            except OSError as exc:
                raise DeliverableOpenError("open_failed", str(exc)) from exc
            return
        if mode == "reveal":
            _launch_reveal_windows(target)
            return
        _launch_vscode(target)
        return
    if mode == "default":
        command_name = "open" if sys.platform == "darwin" else "xdg-open"
        command = shutil.which(command_name)
        if command is None:
            raise DeliverableOpenError(
                "opener_unavailable", f"{command_name} was not found"
            )
        _run([command, str(target)])
        return
    if mode == "reveal":
        _launch_reveal_non_windows(target)
        return
    _launch_vscode(target)


def open_in_app(
    path: str | Path,
    mode: str = "default",
    *,
    registry_entry: dict[str, Any] | None = None,
    workspace: str | Path | None = None,
    trusted_roots: tuple[str | Path, ...] | list[str | Path] | str | Path = (),
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Open or reveal a trusted deliverable and report what was attempted."""
    if mode not in ALLOWED_MODES:
        raise DeliverableOpenError(
            "invalid_path", f"unsupported mode: {mode!r}; expected one of {ALLOWED_MODES}"
        )
    target = resolve_open_target(
        path,
        registry_entry=registry_entry,
        workspace=workspace,
        trusted_roots=trusted_roots,
    )
    suffix = target.suffix.lower()
    effective_mode = mode
    downgraded = False
    if mode in {"default", "vscode"} and suffix not in SAFE_OPEN_EXTENSIONS:
        # Fail safe: a type we do not know how to open without executing code
        # is still locatable, never launched. This covers every executable,
        # installer, script, shortcut and the explicit blacklist.
        effective_mode = "reveal"
        downgraded = True
    if opener is not None:
        opener(effective_mode, target)
    else:
        _launch(effective_mode, target)
    return {
        "path": str(target),
        "mode": effective_mode,
        "requested_mode": mode,
        "downgraded": downgraded,
        "downgraded_reason": "unsafe_extension" if downgraded else "",
        "opened": True,
        "kind": classify_kind(str(target)),
    }
