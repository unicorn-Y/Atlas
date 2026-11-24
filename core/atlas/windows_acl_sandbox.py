"""DEPRECATED legacy shim: Windows write-restricted sandbox (Wave 1 API).

The implementation lives in :mod:`atlas.safety.windows_acl_sandbox` (the one
truth source).  This module keeps the Wave-1 public names importable for
out-of-tree callers and the historical test suite, and contains **no Win32
code of its own**: every name except :func:`run_in_acl_sandbox` and
:class:`AclSandboxResult` is re-exported from the truth source, and the two
legacy names are thin adapters over :class:`~atlas.safety.windows_acl_sandbox.AclSandbox`.

New code should call :func:`atlas.windows_job_sandbox.run_in_job`
(``acl_sandbox=True``) or the truth source directly; this shim exists so the
Wave-1 callers can be retired without a flag day.

Documented behaviour differences (explicit, never silent)
---------------------------------------------------------
1. **Workspace grants are standing.**  The truth source keeps the
   workspace-root ACE + Low label as a cross-session reuse cache and only
   revokes the private-temp grant on dispose.  Therefore
   ``AclSandboxResult.acl_roots_restored`` is ``True`` only when the call
   created **no** standing workspace ACE (legacy ``read-only``, or
   ``workspace-write`` with no existing root); for a real
   ``workspace-write`` call it is ``False``.  The old module restored the
   DACL byte for byte, which the new design deliberately gave up: the deny ACE
   and mandatory label are a standing property of a granted root.
2. **Legacy ``read-only`` keeps its private scratch.**  The old ``read-only``
   granted write access to a private ``atlas-acl-*`` temp directory only; the
   DSH truth source's ``read-only`` grants nothing at all (even temp writes are
   denied).  To keep the legacy contract, the shim runs the truth source in
   ``workspace-write`` mode with **no** writable roots and a capability SID
   that is granted nowhere: the child can write its private temp directory and
   nothing else.  Callers that want the stricter DSH semantics must call the
   truth source directly::

       AclSandbox(writable_dirs=[], mode="read-only")

3. **Capability identity is deterministic.**  ``capability_sid`` is the
   per-workspace SID for ``workspace-write`` (not a per-call random SID) and
   the private-temp SID for legacy ``read-only``.
4. **Preparation failures fail closed.**  Where the old module degraded to
   ``enforced=False`` and still spawned the child, the shim raises
   :class:`atlas.safety.sandbox_escalation.SandboxPreparationError` and the
   command never runs (the truth source's fail-closed contract).
5. **No partial enforcement result.**  ``enforced`` is ``True`` only when the
   token, the grants and the spawn all succeeded; there is no
   "restricted but ungranted" result.
6. **A timeout kills the direct child, not the process tree.**  The old module
   always assigned the child to a Job Object and terminated the whole tree at
   the deadline; the truth source's piped spawn terminates only the direct
   child (see :meth:`AclSandboxChild.wait`).  ``timed_out`` is still reported.

Kept for compatibility: module constant :data:`IS_WINDOWS`, the legacy
:class:`AclSandboxUnavailable`, :func:`acl_available` and the
:class:`AclSandboxResult` field names / :meth:`AclSandboxResult.as_payload`.
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass

#: Every truth-source public name, plus the two legacy adapters below.
from atlas.safety import windows_acl_sandbox as _truth
from atlas.safety.sandbox_escalation import acl_preparation_failure
from atlas.safety.windows_acl_sandbox import *  # noqa: F401,F403 - public API re-export
from atlas.safety.windows_acl_sandbox import (
    AclCleanupError,
    AclSandbox,
    AclSandboxUnavailable,
    ensure_caller_write_owner,
    workspace_write_sid,
)

__all__ = ["AclSandboxResult", "run_in_acl_sandbox", *_truth.__all__]

IS_WINDOWS = sys.platform == "win32"

#: The capability SID the legacy ``read-only`` adapter carries but grants
#: nowhere.  It is derived from a name that can never be a workspace path, so a
#: previous grant can never have materialised it on a real directory.
_UNUSED_WRITE_SID_SEED = "atlas-legacy-shim:read-only-unused-write-capability"


@dataclass(frozen=True)
class AclSandboxResult:
    """The Wave-1 result shape, unchanged in field names.

    See the module docstring for the two fields whose meaning moved:
    ``acl_roots_restored`` and ``capability_sid``.
    """

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    enforced: bool
    mode: str
    capability_sid: str
    writable_roots: tuple[str, ...]
    acl_roots_restored: bool
    detail: str = ""

    def as_payload(self) -> dict:
        return {
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "enforced": self.enforced,
            "mode": self.mode,
            "capability_sid": self.capability_sid,
            "writable_roots": list(self.writable_roots),
            "acl_roots_restored": self.acl_roots_restored,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "detail": self.detail,
        }


def _decode(raw: bytes) -> str:
    """Decode child output (UTF-8 first, GBK fallback; same as the old module)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")


def _prepare_roots(mode: str, workspace_roots: list[str] | None) -> list[str]:
    """Resolve and materialise the grant roots exactly as the old module did.

    Only ``workspace-write`` grants roots; legacy ``read-only`` ignored the
    caller's roots and granted the private scratch alone.
    """
    if mode != "workspace-write":
        return []
    resolved: list[str] = []
    for root in workspace_roots or []:
        path = os.path.abspath(os.fspath(root))
        if not os.path.isdir(path):
            # The old module silently skipped non-existent roots.
            continue
        try:
            ensure_caller_write_owner(path)
        except (OSError, ValueError) as exc:
            raise acl_preparation_failure("legacy shim workspace owner right", exc) from exc
        resolved.append(path)
    return resolved


def run_in_acl_sandbox(
    argv: list[str],
    *,
    mode: str = "workspace-write",
    workspace_roots: list[str] | None = None,
    cwd: str | None = None,
    timeout: float = 120.0,
    command: str | None = None,
) -> AclSandboxResult:
    """Run ``argv`` (or a ``cmd`` line) under the truth source's restricted token.

    Signature and result shape are the Wave-1 ones.  ``command`` is handed to
    ``cmd.exe /d /s /c`` verbatim (the quoting form that survives a redirect);
    ``argv`` is passed through argv semantics.  Both legacy modes get a private
    ``atlas-acl-*`` temp directory whose capability is revoked on dispose;
    ``workspace-write`` additionally grants the existing workspace roots and
    leaves those ACEs standing (see the module docstring).

    Raises :class:`AclSandboxUnavailable` when the host cannot build a
    restricted token, :class:`ValueError` for an unusable request, and
    :class:`atlas.safety.sandbox_escalation.SandboxPreparationError` when host
    preparation fails (the command never runs).
    """
    if not IS_WINDOWS:
        raise AclSandboxUnavailable("write-restricted sandbox is Windows-only")
    if mode not in ("read-only", "workspace-write"):
        raise ValueError(f"unsupported mode for the ACL layer: {mode!r}")

    roots = _prepare_roots(mode, workspace_roots)
    if roots and mode == "workspace-write":
        write_sid = workspace_write_sid(os.path.realpath(roots[0]))
    else:
        # Legacy read-only (and workspace-write without roots): a capability
        # SID is required to enter the truth source's granting mode, but it is
        # granted nowhere, so only the private temp directory is writable.
        write_sid = workspace_write_sid(_UNUSED_WRITE_SID_SEED)

    sandbox = AclSandbox(
        writable_dirs=roots if mode == "workspace-write" else [],
        mode="workspace-write",
        write_sid=write_sid,
        temp_parent=tempfile.gettempdir(),
    )

    cleanup_detail = ""
    try:
        try:
            sandbox.init()
        except AclSandboxUnavailable:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise acl_preparation_failure("legacy shim sandbox init", exc) from exc
        workdir = os.path.abspath(cwd) if cwd else None
        if command is not None:
            child = sandbox.spawn(
                "cmd.exe",
                command_line=f'cmd.exe /d /s /c "{command}"',
                cwd=workdir,
            )
        else:
            if not argv:
                raise ValueError("run_in_acl_sandbox requires argv or command")
            child = sandbox.spawn(argv[0], list(argv[1:]), cwd=workdir)
        settled = child.wait(timeout)
    finally:
        try:
            sandbox.dispose()
        except AclCleanupError as exc:  # cleanup must not hide the child result
            cleanup_detail = f"; cleanup failures: {exc}"

    granted_roots = tuple(sandbox.writable_dirs)
    temp_dir = sandbox.temp_dir
    writable = ((temp_dir,) if temp_dir else ()) + granted_roots
    standing = bool(granted_roots)
    if mode == "workspace-write" and standing:
        detail = (
            "workspace ACE is standing (reuse cache); the private-temp capability "
            "is revoked on dispose"
        )
    else:
        detail = "private-temp capability revoked on dispose"
    if cleanup_detail:
        detail += cleanup_detail
    return AclSandboxResult(
        exit_code=settled.exit_code,
        stdout=_decode(settled.stdout),
        stderr=_decode(settled.stderr),
        timed_out=settled.timed_out,
        enforced=True,
        mode=mode,
        capability_sid=(
            (sandbox.write_sid if standing else sandbox.temp_write_sid) or ""
        ),
        writable_roots=writable,
        acl_roots_restored=not standing and not cleanup_detail,
        detail=detail,
    )
