"""Local Office operations through the Atlas CLI (``atlas office``).

Calls are synchronous and never create a session or a model request. The CLI
owns the conversion deadline, engine termination, and failed-output cleanup;
this module only builds the argv and validates the JSON it gets back.

The result shape mirrors the DSH Python SDK contract (``backend``,
``outputPath``, ``missingFonts``) so callers can switch runtimes without
rewriting their result handling.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence

from .errors import HarnessError, SdkProtocolError


class OfficeError(HarnessError):
    """A refused or failed Office operation, including its CLI code and exit status."""

    def __init__(self, code: str, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


@dataclass(frozen=True)
class ConversionResult:
    """Saved conversion output and any fonts the engine reported missing.

    ``backend`` is ``native`` for the LibreOffice engine; Atlas has no wasm
    fallback, so a machine without an engine raises :class:`OfficeError`
    instead of quietly switching backends. ``missing_fonts`` is always empty
    for native conversions because LibreOffice reports substituted fonts only
    as a warning on stderr, never as a declaration in the result.
    """

    backend: Literal["native", "wasm"]
    output_path: Path
    missing_fonts: tuple[str, ...]


_LAUNCH_ARGS: tuple[str, ...] = ("atlas",)


def set_launch_args(command: str | Sequence[str]) -> None:
    """Point this module at a different Atlas launcher (tests, side-by-side installs)."""
    resolved = (command,) if isinstance(command, str) else tuple(command)
    if not resolved:
        raise ValueError("launch command must not be empty")
    global _LAUNCH_ARGS
    _LAUNCH_ARGS = resolved


def _run(arguments: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    command = [*_LAUNCH_ARGS, *arguments]
    return subprocess.run(  # noqa: S603 - fixed launcher, argument list, no shell
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=os.environ.copy(),
    )


def _failure(process: subprocess.CompletedProcess[str]) -> OfficeError:
    try:
        payload = json.loads(process.stderr)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("code"), str):
        return OfficeError(
            payload["code"],
            str(payload.get("error") or payload["code"]),
            process.returncode,
        )
    message = (process.stderr or "").strip() or "Office CLI exited without a diagnostic."
    return OfficeError("failed", message, process.returncode)


def convert(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    *,
    sheet: str | None = None,
    timeout: float | None = None,
) -> ConversionResult:
    """Export an Office file to the format named by the fresh output's extension.

    ``sheet`` selects one worksheet for CSV export. Paths may be relative to
    cwd. Existing output is refused and a failed conversion leaves no partial
    file (the CLI enforces both); invalid result JSON raises
    :class:`SdkProtocolError`, and a refused/failed run raises
    :class:`OfficeError`.
    """
    arguments = [
        "office", "convert",
        "--input", os.fspath(input_path),
        "--output", os.fspath(output_path),
    ]
    if sheet is not None:
        arguments.extend(("--sheet", sheet))
    process = _run(arguments, timeout=timeout)
    if process.returncode != 0:
        raise _failure(process)
    try:
        payload = json.loads(process.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise SdkProtocolError("Office CLI returned an invalid result.") from exc
    if not isinstance(payload, dict):
        raise SdkProtocolError("Office CLI returned an invalid result.")
    backend = payload.get("backend")
    output = payload.get("outputPath")
    missing = payload.get("missingFonts")
    if backend not in {"native", "wasm"} or not isinstance(output, str):
        raise SdkProtocolError("Office CLI returned an invalid result.")
    if not isinstance(missing, list) or not all(isinstance(item, str) for item in missing):
        raise SdkProtocolError("Office CLI returned an invalid result.")
    return ConversionResult(
        backend=backend,
        output_path=Path(output),
        missing_fonts=tuple(missing),
    )