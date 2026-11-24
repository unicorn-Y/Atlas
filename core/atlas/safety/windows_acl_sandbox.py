"""Windows write-restricted sandbox: a real filesystem boundary per call.

Ported from DSH ``packages/sandbox/sandbox-windows-acl`` (master ``2e39e704``)
to pure-stdlib Python + ``ctypes``.  The mechanism is the one DSH verified on
Windows 11 26200:

* a ``WRITE_RESTRICTED`` restricted token whose restricting list carries the
  caller's logon SID, Everyone, and one or two deterministic capability SIDs
  (a per-workspace SID and a per-private-temp-directory SID);
* one ACE per granted directory naming that capability SID, a Deny ACE that
  removes the ambient ``FILE_DELETE_CHILD`` right from the world SID, and a
  Low no-write-up mandatory label -- all three applied in ONE
  ``SetNamedSecurityInfoW`` call;
* a token lowered to Low integrity (``S-1-16-4096``), so the mandatory label,
  not just the DACL, denies writes outside the granted roots;
* read-merge-write DACL edits under a per-path ``LockFileEx`` lock, checking
  every Win32 call and closing/LocalFree-ing every OS allocation.

Why the deny and the label exist (both are load-bearing):

* Windows can also authorize a delete from the *parent* directory's
  ``FILE_DELETE_CHILD`` right, which the write-restricted pass-2 intersection
  never sees; denying that right to Everyone on each granted root leaves the
  capability ACE's ``DELETE`` bit as the only delete authority inside it.
* The intersection covers only the object's own access check.  The Low
  mandatory label denies write-class access to every higher-integrity object,
  covering the remaining ambient paths.

Stated boundaries (inherent to restricted tokens, not this port):

* writes are restricted; reads, network, and process visibility are not;
* console isolation is unavailable -- ``CREATE_NO_WINDOW`` /
  ``CREATE_NEW_CONSOLE`` children die with ``STATUS_DLL_INIT_FAILED``
  (``0xC0000142``) under the restriction;
* the private temp directory and every writable directory must be owned by
  the caller and grant ``WRITE_DAC``/``WRITE_OWNER`` (the label lives in the
  SACL); a Full-control directory the caller created satisfies both;
* workspace grants are STANDING (the cross-session reuse cache, never
  revoked by ``dispose``); temp grants are revocable;
* a NULL DACL cannot round-trip: a grant builds an explicit DACL from it and
  a revoke leaves an empty (deny-all) DACL rather than the original NULL.

Importing this module on a non-Windows host is safe: the Win32 bindings are
built only under :data:`IS_WINDOWS`, and every Win32 entry point raises
:class:`AclSandboxUnavailable` instead of touching a missing library.

This is the **single truth source** for Windows process confinement.  The
Wave-1 module ``atlas.windows_acl_sandbox`` is superseded and no longer on any
production path: callers enter through
:func:`atlas.windows_job_sandbox.run_in_job` (``acl_sandbox=True``), which
classifies failures with :mod:`atlas.safety.sandbox_escalation`.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

from atlas.safety.sandbox_policy import is_execution_world_path

__all__ = [
    "ACL_DIAGNOSIS_SKILL",
    "AclCleanupError",
    "AclDiagnosisSkillRegistration",
    "AclSandbox",
    "AclSandboxChild",
    "AclSandboxChildResult",
    "AclSandboxUnavailable",
    "AclSkillDocument",
    "AclWriteGrant",
    "CurrentSecurity",
    "ExitResult",
    "LabelEdit",
    "RUNNER_FAILURE_EXIT",
    "RUNNER_SIGNATURE",
    "RunnerArgs",
    "RunnerFailure",
    "SpawnedInheritedProcess",
    "Win32Bindings",
    "acl_available",
    "alloc_bytes",
    "alloc_overlapped",
    "assert_private_temp_disjoint",
    "assert_temp_root_outside_workspace",
    "bindings",
    "build_explicit_access",
    "build_low_label_acl",
    "build_restricting_sids",
    "build_runner_argv",
    "contains_directory",
    "create_restricted_token",
    "decode_ptr_at",
    "decode_uint8_at",
    "decode_uint16_at",
    "decode_uint32_at",
    "encode_uint32",
    "ensure_caller_write_owner",
    "fail",
    "ffi_types",
    "find_logon_sid",
    "free_sid_best_effort",
    "get_temp_path",
    "grant_write",
    "has_exact_entry",
    "has_exact_deny",
    "has_exact_grant",
    "has_exact_label",
    "is_invalid_handle",
    "is_temp_root_inside_workspace",
    "main",
    "make_well_known_sid",
    "merge_and_apply",
    "open_current_process_token",
    "parse_args",
    "parse_skill",
    "ptr_address",
    "read_current_security",
    "register_acl_diagnosis_skill",
    "require_directory",
    "restrict_token_integrity",
    "revoke_write",
    "same_sid_at",
    "set_token_default_dacl_grant",
    "spawn_sandboxed",
    "spawn_sandboxed_inherited",
    "temp_write_sid",
    "wait_for_exit",
    "win32",
    "win32_sync",
    "with_path_lock",
    "workspace_write_sid",
]

IS_WINDOWS = sys.platform == "win32"

# --- Win32 constants (mirror of DSH win32-abi.ts) ---------------------------

PROCESS_QUERY_INFORMATION = 0x0400
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
SE_GROUP_LOGON_ID = 0xC0000000
STANDARD_RIGHTS_WRITE = 0x00020000
FILE_GENERIC_WRITE = 0x00120116
DELETE = 0x00010000
FILE_DELETE_CHILD = 0x0040
#: Write + delete + child-delete, WITHOUT WRITE_DAC/WRITE_OWNER: a confined
#: child must not be able to widen its own boundary.  Displays as "Modify".
GRANT_MASK = (FILE_GENERIC_WRITE | DELETE | FILE_DELETE_CHILD) & ~STANDARD_RIGHTS_WRITE
FILE_ALL_ACCESS = 0x1F01FF
DISABLE_MAX_PRIVILEGE = 0x0001
LUA_TOKEN = 0x0004
WRITE_RESTRICTED = 0x0008
WinWorldSid = 1
TokenGroups = 2
TokenDefaultDacl = 6
TokenIntegrityLevel = 25
SE_GROUP_INTEGRITY = 0x00000020
WinLowLabelSid = 66
DACL_SECURITY_INFORMATION = 0x00000004
LABEL_SECURITY_INFORMATION = 0x00000010
SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
SYSTEM_MANDATORY_LABEL_NO_WRITE_UP = 0x00000001
TOKEN_MANDATORY_LABEL_SIZE = 16
ACL_HEADER_SIZE = 8
MANDATORY_ACE_OVERHEAD = 8
ACL_REVISION = 2
LPTR = 0x0040
SE_FILE_OBJECT = 1
TRUSTEE_IS_UNKNOWN = 0
TRUSTEE_IS_SID = 0
NO_MULTIPLE_TRUSTEE = 0
GRANT_ACCESS = 1
DENY_ACCESS = 3
REVOKE_ACCESS = 4
SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x00000003
CONTAINER_INHERIT_ACE = 0x00000002
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
INHERITED_ACE = 0x10
SID_MAX_SUB_AUTHORITIES = 15
SECURITY_MAX_SID_SIZE = 68
MAX_PATH = 260
ERROR_SUCCESS = 0
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_LOCK_VIOLATION = 33
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
READ_CONTROL = 0x00020000
FILE_WRITE_DAC = 0x00040000
FILE_WRITE_OWNER = 0x00080000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
OPEN_EXISTING = 3
TokenUser = 1
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_ALWAYS = 4
LOCKFILE_EXCLUSIVE_LOCK = 0x0002
LOCKFILE_FAIL_IMMEDIATELY = 0x0001
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
WAIT_FAILED = 0xFFFFFFFF
STILL_ACTIVE = 259
HANDLE_FLAG_INHERIT = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_SUSPENDED = 0x00000004
STD_INPUT_HANDLE = -10 & 0xFFFFFFFF
STD_OUTPUT_HANDLE = -11 & 0xFFFFFFFF
STD_ERROR_HANDLE = -12 & 0xFFFFFFFF
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
MAXIMUM_ALLOWED_SDDL_ACL_SIZE = 1_048_576


class AclSandboxUnavailable(RuntimeError):  # noqa: N818 - DSH public name, kept for parity
    """This host cannot build the write-restricted boundary (non-Windows)."""


class AclCleanupError(RuntimeError):
    """Cleanup completed with one or more failures (DSH ``AggregateError``).

    ``failures`` holds every exception encountered, in order; the message says
    how many.  It is raised only after every cleanup step was attempted.
    """

    def __init__(self, message: str, failures: Sequence[BaseException]):
        super().__init__(message)
        self.failures = tuple(failures)


def _win32_error(api: str, code: int, detail: str = "") -> OSError:
    """Build the checked Win32 error every call raises.

    ``winerror`` carries the exact code (the ledger asks for it); the text adds
    the API name, the code, and the formatted system message when available.
    """
    try:
        system = ctypes.FormatError(code).strip()
    except (OSError, ValueError, TypeError):
        # formatting must never mask the failure
        system = ""
    message = f"{api} failed with Win32 error {code}"
    if system:
        message = f"{message}: {system}"
    if detail:
        message = f"{message} ({detail})"
    error = OSError(code, message)
    error.winerror = code  # type: ignore[attr-defined]
    error.api = api  # type: ignore[attr-defined]
    return error


def _last_error_error(api: str, detail: str = "") -> OSError:
    return _win32_error(api, ctypes.get_last_error(), detail)


# --- path boundary (port of DSH path-boundary.ts) ---------------------------


def _reject_non_absolute(path: object, label: str) -> str:
    """Require an absolute execution-world path without NUL bytes.

    Reuses the Wave 1 :func:`atlas.safety.sandbox_policy.is_execution_world_path`
    check, so this layer cannot accept a spelling the policy layer rejects
    (a path with a NUL byte, a single-rooted ``\\foo``, or a relative path).
    """
    if not isinstance(path, str):
        raise ValueError(f"{label} must be a string, got {type(path).__name__}")
    if not is_execution_world_path(path, windows=IS_WINDOWS):
        raise ValueError(
            f"{label} must be an absolute execution-world path without NUL bytes: {path!r}"
        )
    return path


def _canonical_directory(path: str, label: str) -> str:
    """Canonicalize one existing directory for boundary comparisons.

    ``realpath`` resolves junctions/symlinks and the 8.3 alias spelling;
    ``normcase`` folds case on Windows, so two spellings of one directory
    compare equal.  The path must exist -- every boundary decision here is
    about a directory that will actually receive a grant.
    """
    _reject_non_absolute(path, label)
    resolved = os.path.realpath(path)
    if not os.path.isdir(resolved):
        raise ValueError(f"{label} does not exist or is not a directory: {resolved}")
    return os.path.normcase(resolved)


def contains_directory(root: str, candidate: str) -> bool:
    """Whether *candidate* is the same canonical directory as *root* or below it.

    Both paths are canonicalized and must exist.  Equality counts as
    containment (a workspace is inside itself).
    """
    canonical_root = _canonical_directory(root, "root")
    canonical_candidate = _canonical_directory(candidate, "candidate")
    try:
        return os.path.commonpath([canonical_root, canonical_candidate]) == canonical_root
    except ValueError:
        # Different drives cannot share a common path; neither contains the other.
        return False


def is_temp_root_inside_workspace(workspace_root: str, temp_root: str) -> bool:
    """Whether the canonical workspace contains the canonical temp root.

    A temp parent inside the workspace would give every private child created
    below it the standing workspace capability -- the two grants would merge.
    """
    return contains_directory(workspace_root, temp_root)


def assert_temp_root_outside_workspace(workspace_root: str, temp_root: str) -> None:
    """Reject a temp root that is the workspace or lies inside it."""
    if is_temp_root_inside_workspace(workspace_root, temp_root):
        raise ValueError(
            "Windows ACL temp root must be outside the workspace: "
            f"workspace={workspace_root}; temp={temp_root}"
        )


def assert_private_temp_disjoint(writable_dirs: Iterable[str], temp_dir: str) -> None:
    """Reject overlap between the private temp directory and any writable dir.

    Either inheritance direction merges the two capabilities: a temp dir inside
    a writable dir inherits the workspace ACE, and a writable dir inside the
    temp dir inherits the temp ACE.  Both are rejected.
    """
    for writable_dir in writable_dirs:
        if contains_directory(writable_dir, temp_dir) or contains_directory(temp_dir, writable_dir):
            raise ValueError(
                "AclSandbox private temp directory must be disjoint from "
                f"writable directories: writable={writable_dir}; temp={temp_dir}"
            )


# --- capability SID derivation (port of workspace-sid.ts) -------------------

_SUB_AUTHORITY_LIMIT = 2**30 - 1


def _capability_sid(digest: bytes, *, extra_sub_authority: bool = False) -> str:
    first = int.from_bytes(digest[0:4], "little") % _SUB_AUTHORITY_LIMIT + 1
    second = int.from_bytes(digest[4:8], "little") % _SUB_AUTHORITY_LIMIT + 1
    suffix = "-1" if extra_sub_authority else ""
    return f"S-1-4-{first}-{second}{suffix}"


def workspace_write_sid(workspace_root: str) -> str:
    """Derive the per-workspace write SID (``S-1-4-x-y``).

    Deterministic from the canonical workspace path, so every confined
    execution of the same workspace -- across sessions, restarts, and calls --
    carries the same write identity.  The workspace-root ACE therefore
    materializes once per workspace per machine and later provisions hit the
    exact-ACE skip instead of re-propagating the whole tree.

    The caller MUST pass the canonical path (``os.path.realpath``); an alias
    spelling derives a second identity, which is self-healing at the cost of
    one extra tree propagation.  The SID string itself is not a secret: its
    power is defined solely by the ACEs that name it.
    """
    if not isinstance(workspace_root, str) or not workspace_root:
        raise ValueError("workspace_write_sid requires a non-empty canonical path")
    digest = hashlib.sha256(workspace_root.encode("utf-8")).digest()
    return _capability_sid(digest)


def temp_write_sid(temp_dir: str) -> str:
    """Derive one private temp directory's write SID (``S-1-4-x-y-1``).

    The random directory path is the capability identity; the fixed third
    sub-authority domain-separates the result from every two-sub-authority
    workspace SID, so sibling sessions sharing a workspace cannot use the
    standing workspace capability inside one another's temp trees.
    """
    if not isinstance(temp_dir, str) or not temp_dir:
        raise ValueError("temp_write_sid requires a non-empty canonical path")
    digest = hashlib.sha256(b"temp\x00" + temp_dir.encode("utf-8")).digest()
    return _capability_sid(digest, extra_sub_authority=True)


# --- Win32 bindings ---------------------------------------------------------

if IS_WINDOWS:  # pragma: no branch - import-time platform guard
    from ctypes import wintypes as _wt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _POINTER_SIZE = ctypes.sizeof(ctypes.c_void_p)
    _SID_AND_ATTRIBUTES_SIZE = 8 if _POINTER_SIZE == 4 else 16
    _TOKEN_GROUPS_OFFSET = 4 if _POINTER_SIZE == 4 else 8

    class _SID_AND_ATTRIBUTES(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", _wt.DWORD)]

    class _TRUSTEE_W(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [
            ("pMultipleTrustee", ctypes.c_void_p),
            ("MultipleTrusteeOperation", ctypes.c_int),
            ("TrusteeForm", ctypes.c_int),
            ("TrusteeType", ctypes.c_int),
            ("ptstrName", ctypes.c_void_p),
        ]

    class _EXPLICIT_ACCESS_W(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [
            ("grfAccessPermissions", _wt.DWORD),
            ("grfAccessMode", ctypes.c_int),
            ("grfInheritance", _wt.DWORD),
            ("Trustee", _TRUSTEE_W),
        ]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", _wt.DWORD)]

    class _TOKEN_DEFAULT_DACL(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [("DefaultDacl", ctypes.c_void_p)]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", _wt.DWORD),
            ("OffsetHigh", _wt.DWORD),
            ("hEvent", _wt.HANDLE),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", _wt.DWORD),
            ("lpReserved", _wt.LPWSTR),
            ("lpDesktop", _wt.LPWSTR),
            ("lpTitle", _wt.LPWSTR),
            ("dwX", _wt.DWORD),
            ("dwY", _wt.DWORD),
            ("dwXSize", _wt.DWORD),
            ("dwYSize", _wt.DWORD),
            ("dwXCountChars", _wt.DWORD),
            ("dwYCountChars", _wt.DWORD),
            ("dwFillAttribute", _wt.DWORD),
            ("dwFlags", _wt.DWORD),
            ("wShowWindow", _wt.WORD),
            ("cbReserved2", _wt.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", _wt.HANDLE),
            ("hStdOutput", _wt.HANDLE),
            ("hStdError", _wt.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [
            ("hProcess", _wt.HANDLE),
            ("hThread", _wt.HANDLE),
            ("dwProcessId", _wt.DWORD),
            ("dwThreadId", _wt.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", _wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", _wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", _wt.DWORD),
            ("SchedulingClass", _wt.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _bind() -> None:
        _handle = _wt.HANDLE
        _dword = _wt.DWORD
        _bool = _wt.BOOL

        _kernel32.GetCurrentProcess.argtypes = []
        _kernel32.GetCurrentProcess.restype = _handle
        _kernel32.OpenProcess.argtypes = [_dword, _bool, _dword]
        _kernel32.OpenProcess.restype = _handle
        _kernel32.OpenProcessToken.argtypes = [_handle, _dword, ctypes.POINTER(_handle)]
        _kernel32.OpenProcessToken.restype = _bool
        _kernel32.CloseHandle.argtypes = [_handle]
        _kernel32.CloseHandle.restype = _bool
        _kernel32.LocalAlloc.argtypes = [_wt.UINT, ctypes.c_size_t]
        _kernel32.LocalAlloc.restype = ctypes.c_void_p
        _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        _kernel32.LocalFree.restype = ctypes.c_void_p
        _kernel32.GetTempPathW.argtypes = [_dword, _wt.LPWSTR]
        _kernel32.GetTempPathW.restype = _dword
        _kernel32.GetStdHandle.argtypes = [_dword]
        _kernel32.GetStdHandle.restype = _handle
        _kernel32.CreateFileW.argtypes = [
            _wt.LPCWSTR, _dword, _dword, ctypes.c_void_p, _dword, _dword, _handle,
        ]
        _kernel32.CreateFileW.restype = _handle
        _kernel32.LockFileEx.argtypes = [
            _handle, _dword, _dword, _dword, _dword, ctypes.POINTER(_OVERLAPPED),
        ]
        _kernel32.LockFileEx.restype = _bool
        _kernel32.UnlockFileEx.argtypes = [
            _handle, _dword, _dword, _dword, ctypes.POINTER(_OVERLAPPED),
        ]
        _kernel32.UnlockFileEx.restype = _bool
        _kernel32.CreatePipe.argtypes = [
            ctypes.POINTER(_handle), ctypes.POINTER(_handle), ctypes.c_void_p, _dword,
        ]
        _kernel32.CreatePipe.restype = _bool
        _kernel32.SetHandleInformation.argtypes = [_handle, _dword, _dword]
        _kernel32.SetHandleInformation.restype = _bool
        _kernel32.ReadFile.argtypes = [
            _handle, ctypes.c_void_p, _dword, ctypes.POINTER(_dword), ctypes.c_void_p,
        ]
        _kernel32.ReadFile.restype = _bool
        _kernel32.WaitForSingleObject.argtypes = [_handle, _dword]
        _kernel32.WaitForSingleObject.restype = _dword
        _kernel32.GetExitCodeProcess.argtypes = [_handle, ctypes.POINTER(_dword)]
        _kernel32.GetExitCodeProcess.restype = _bool
        _kernel32.TerminateProcess.argtypes = [_handle, _wt.UINT]
        _kernel32.TerminateProcess.restype = _bool
        _kernel32.ResumeThread.argtypes = [_handle]
        _kernel32.ResumeThread.restype = _dword
        _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, _wt.LPCWSTR]
        _kernel32.CreateJobObjectW.restype = _handle
        _kernel32.SetInformationJobObject.argtypes = [
            _handle, ctypes.c_int, ctypes.c_void_p, _dword,
        ]
        _kernel32.SetInformationJobObject.restype = _bool
        _kernel32.AssignProcessToJobObject.argtypes = [_handle, _handle]
        _kernel32.AssignProcessToJobObject.restype = _bool
        _kernel32.TerminateJobObject.argtypes = [_handle, _wt.UINT]
        _kernel32.TerminateJobObject.restype = _bool

        _advapi32.ConvertStringSidToSidW.argtypes = [
            _wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
        ]
        _advapi32.ConvertStringSidToSidW.restype = _bool
        _advapi32.CreateWellKnownSid.argtypes = [
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_dword),
        ]
        _advapi32.CreateWellKnownSid.restype = _bool
        _advapi32.IsValidSid.argtypes = [ctypes.c_void_p]
        _advapi32.IsValidSid.restype = _bool
        _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
        _advapi32.GetLengthSid.restype = _dword
        _advapi32.CopySid.argtypes = [_dword, ctypes.c_void_p, ctypes.c_void_p]
        _advapi32.CopySid.restype = _bool
        _advapi32.GetTokenInformation.argtypes = [
            _handle, ctypes.c_int, ctypes.c_void_p, _dword, ctypes.POINTER(_dword),
        ]
        _advapi32.GetTokenInformation.restype = _bool
        _advapi32.SetTokenInformation.argtypes = [
            _handle, ctypes.c_int, ctypes.c_void_p, _dword,
        ]
        _advapi32.SetTokenInformation.restype = _bool
        _advapi32.CreateRestrictedToken.argtypes = [
            _handle, _dword, _dword, ctypes.POINTER(_SID_AND_ATTRIBUTES),
            _dword, ctypes.c_void_p, _dword, ctypes.POINTER(_SID_AND_ATTRIBUTES),
            ctypes.POINTER(_handle),
        ]
        _advapi32.CreateRestrictedToken.restype = _bool
        _advapi32.SetEntriesInAclW.argtypes = [
            ctypes.c_ulong, ctypes.POINTER(_EXPLICIT_ACCESS_W), ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        _advapi32.SetEntriesInAclW.restype = _dword
        _advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, _dword, _dword]
        _advapi32.InitializeAcl.restype = _bool
        _advapi32.AddMandatoryAce.argtypes = [
            ctypes.c_void_p, _dword, _dword, _dword, ctypes.c_void_p,
        ]
        _advapi32.AddMandatoryAce.restype = _bool
        _advapi32.GetNamedSecurityInfoW.argtypes = [
            _wt.LPCWSTR, ctypes.c_int, _dword,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        _advapi32.GetNamedSecurityInfoW.restype = _dword
        _advapi32.SetNamedSecurityInfoW.argtypes = [
            _wt.LPCWSTR, ctypes.c_int, _dword,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        _advapi32.SetNamedSecurityInfoW.restype = _dword
        _advapi32.CreateProcessAsUserW.argtypes = [
            _handle, _wt.LPWSTR, _wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
            _bool, _dword, ctypes.c_void_p, _wt.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        _advapi32.CreateProcessAsUserW.restype = _bool

    _bind()


@dataclass(frozen=True)
class Win32Bindings:
    """The cached ACL/token/job binding table (DSH ``Win32Bindings``).

    Off Windows this class is never constructed; :func:`win32_sync` raises
    :class:`AclSandboxUnavailable` instead, so a caller cannot mistake a
    missing table for an enforceable host.
    """

    handle: Any
    dword: Any
    get_last_error: Any
    close_handle: Any
    get_std_handle: Any
    create_process_as_user: Any
    resume_thread: Any
    create_job_object: Any
    set_information_job_object: Any
    assign_process_to_job_object: Any
    terminate_job_object: Any
    wait_for_single_object: Any
    get_exit_code_process: Any
    terminate_process: Any
    local_alloc: Any
    local_free: Any
    types: dict[str, Any]


_BINDINGS: Win32Bindings | None = None


def bindings() -> Win32Bindings:
    """Resolve (and cache) the ACL/token/Job binding table."""
    global _BINDINGS
    if _BINDINGS is not None:
        return _BINDINGS
    _require_windows()
    _BINDINGS = Win32Bindings(
        handle=_wt.HANDLE,
        dword=_wt.DWORD,
        get_last_error=ctypes.get_last_error,
        close_handle=_kernel32.CloseHandle,
        get_std_handle=_kernel32.GetStdHandle,
        create_process_as_user=_advapi32.CreateProcessAsUserW,
        resume_thread=_kernel32.ResumeThread,
        create_job_object=_kernel32.CreateJobObjectW,
        set_information_job_object=_kernel32.SetInformationJobObject,
        assign_process_to_job_object=_kernel32.AssignProcessToJobObject,
        terminate_job_object=_kernel32.TerminateJobObject,
        wait_for_single_object=_kernel32.WaitForSingleObject,
        get_exit_code_process=_kernel32.GetExitCodeProcess,
        terminate_process=_kernel32.TerminateProcess,
        local_alloc=_kernel32.LocalAlloc,
        local_free=_kernel32.LocalFree,
        types=ffi_types(),
    )
    return _BINDINGS


def win32_sync() -> Win32Bindings:
    """Resolve the cached ACL/token binding table synchronously."""
    return bindings()


async def win32() -> Win32Bindings:
    """Resolve the cached ACL/token binding table (async callers).

    The table is pure ctypes state, so this never blocks; the async shape is
    the DSH port contract and lets the async composition await capability
    resolution before choosing a backend.
    """
    return bindings()


@dataclass(frozen=True)
class ExitResult:
    """A settled confined child: exit code plus whether the deadline fired."""

    exit_code: int
    timed_out: bool = False


@dataclass(frozen=True)
class SpawnedInheritedProcess:
    """A restricted-token child in a kill-on-close Job with inherited stdio."""

    pid: int
    process: int
    job: int


def _job_object_with_kill_on_close(api: Win32Bindings) -> int:
    job = ptr_address(api.create_job_object(None, None))
    if is_invalid_handle(job):
        raise _last_error_error("CreateJobObjectW")
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not api.set_information_job_object(
        job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
    ):
        code = api.get_last_error()
        _close_best_effort(job)
        raise _win32_error("SetInformationJobObject", code, "kill-on-job-close")
    return job


def _inherited_standard_handles(api: Win32Bindings) -> tuple[int, int, int]:
    """Resolve the caller's current std handles, refusing a closed stdio."""
    values: list[int] = []
    for identifier, label in (
        (STD_INPUT_HANDLE, "stdin"),
        (STD_OUTPUT_HANDLE, "stdout"),
        (STD_ERROR_HANDLE, "stderr"),
    ):
        handle = ptr_address(api.get_std_handle(identifier))
        if is_invalid_handle(handle):
            raise _last_error_error("GetStdHandle", label)
        values.append(handle)
    return values[0], values[1], values[2]


def spawn_sandboxed_inherited(
    api: Win32Bindings,
    token: int,
    *,
    command: str,
    args: Sequence[str] = (),
    cwd: str,
    env: Mapping[str, str] | None = None,
    command_line: str | None = None,
) -> SpawnedInheritedProcess:
    """Spawn a restricted-token child in a kill-on-close Job, stdio inherited.

    This is the runner's spawn shape: bytes flow straight through, the Job
    handle is owned by the caller, and the child is created suspended so the
    job assignment happens before its first instruction.  Every failure closes
    what it opened and raises; the caller never receives an unconfined child.
    """
    _require_windows()
    if not command or not isinstance(command, str):
        raise ValueError("spawn_sandboxed_inherited requires a non-empty command")
    if command_line is not None and args:
        raise ValueError("spawn_sandboxed_inherited accepts args or command_line, not both")
    cwd_path = os.path.abspath(os.fspath(cwd))
    if not os.path.isdir(cwd_path):
        raise ValueError(f"spawn cwd is not a directory: {cwd_path!r}")
    merged_env = {str(key): str(value) for key, value in (env or {}).items()}
    env_block = _encode_environment(merged_env)
    stdin_handle, stdout_handle, stderr_handle = _inherited_standard_handles(api)
    startup = _STARTUPINFOW()
    startup.cb = ctypes.sizeof(_STARTUPINFOW)
    startup.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    startup.wShowWindow = SW_HIDE
    startup.hStdInput = _wt.HANDLE(stdin_handle)
    startup.hStdOutput = _wt.HANDLE(stdout_handle)
    startup.hStdError = _wt.HANDLE(stderr_handle)
    info = _PROCESS_INFORMATION()
    line = ctypes.create_unicode_buffer(
        command_line if command_line is not None else subprocess.list2cmdline([command, *args])
    )
    job = 0
    process = 0
    thread = 0
    try:
        job = _job_object_with_kill_on_close(api)
        created = api.create_process_as_user(
            token,
            None,
            line,
            None,
            None,
            True,
            CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED,
            ctypes.cast(env_block, ctypes.c_void_p),
            cwd_path,
            ctypes.byref(startup),
            ctypes.byref(info),
        )
        if not created:
            raise _last_error_error(
                "CreateProcessAsUserW", f"command: {command}, cwd: {cwd_path}"
            )
        process = ptr_address(info.hProcess)
        thread = ptr_address(info.hThread)
        if not process or not thread:
            raise AclSandboxUnavailable(
                "CreateProcessAsUserW returned null process/thread handles "
                f"(pid {info.dwProcessId})"
            )
        if not api.assign_process_to_job_object(job, process):
            raise _last_error_error(
                "AssignProcessToJobObject", f"pid {int(info.dwProcessId)}"
            )
        suspended = ptr_address(api.resume_thread(thread))
        if suspended == 0xFFFFFFFF:
            raise _last_error_error("ResumeThread", f"pid {int(info.dwProcessId)}")
        _close(thread, "inherited child thread handle")
        thread = 0
        return SpawnedInheritedProcess(
            pid=int(info.dwProcessId), process=process, job=job
        )
    except BaseException:
        _close(thread, "inherited child thread handle")
        _close(process, "inherited child process handle")
        if job:
            api.terminate_job_object(job, 1)
            _close(job, "inherited child job handle")
        raise


def wait_for_exit(
    api: Win32Bindings,
    process: int,
    timeout: float | None = None,
) -> ExitResult:
    """Wait for a restricted child, terminate on deadline, close its handle.

    The process handle is caller-owned and always closed, even on failure, so a
    settled child cannot leak a handle.  ``timed_out`` is reported rather than
    hidden; the tree is the Job's responsibility, not this function's.
    """
    _require_windows()
    if not process or is_invalid_handle(process):
        raise ValueError("wait_for_exit requires a live process handle")
    timed_out = False
    wait_ms = INFINITE if timeout is None else max(0, int(timeout * 1000))
    waited = api.wait_for_single_object(process, wait_ms)
    if waited == WAIT_TIMEOUT:
        timed_out = True
        api.terminate_process(process, 1)
        api.wait_for_single_object(process, 5000)
    elif waited == WAIT_FAILED:
        code = api.get_last_error()
        _close_best_effort(process)
        raise _win32_error("WaitForSingleObject", code)
    code_slot = _wt.DWORD(STILL_ACTIVE)
    encode_uint32(ctypes.addressof(code_slot), STILL_ACTIVE)
    try:
        if not api.get_exit_code_process(process, ctypes.byref(code_slot)):
            raise _last_error_error("GetExitCodeProcess")
    finally:
        _close(process, "confined child process handle")
    return ExitResult(exit_code=int(code_slot.value), timed_out=timed_out)


def spawn_sandboxed(
    api: Win32Bindings,
    token: int,
    *,
    command: str,
    args: Sequence[str] = (),
    cwd: str,
    env: Mapping[str, str] | None = None,
    command_line: str | None = None,
    temp_dir: str | None = None,
) -> AclSandboxChild:
    """Spawn a restricted-token child with piped stdio.

    The module-level form of the piped path, so :class:`AclSandbox.spawn` stays
    a lifecycle owner rather than a second spawn implementation.
    """
    spawner = _BoundTokenSpawner(api, token)
    return spawner.spawn(
        command, args, cwd=cwd, env=env, command_line=command_line, temp_dir=temp_dir
    )


class _BoundTokenSpawner:
    """The piped-spawn half of :class:`AclSandbox` bound to an existing token."""

    def __init__(self, api: Win32Bindings, token: int) -> None:
        self._api = api
        self._token = token

    def spawn(
        self,
        command: str,
        args: Sequence[str] = (),
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        command_line: str | None = None,
        temp_dir: str | None = None,
    ) -> AclSandboxChild:
        cwd_path = os.path.abspath(os.fspath(cwd)) if cwd is not None else os.getcwd()
        merged_env: dict[str, str] = dict(os.environ)
        if temp_dir:
            merged_env["TMP"] = temp_dir
            merged_env["TEMP"] = temp_dir
        if env:
            merged_env.update({str(key): str(value) for key, value in env.items()})
        env_block = _encode_environment(merged_env)
        pipes: list[int] = []
        process = 0
        thread = 0
        stdout_drain: _Drain | None = None
        stderr_drain: _Drain | None = None
        try:
            stdin_read, stdin_write = _create_pipe()
            pipes.extend((stdin_read, stdin_write))
            stdout_read, stdout_write = _create_pipe()
            pipes.extend((stdout_read, stdout_write))
            stderr_read, stderr_write = _create_pipe()
            pipes.extend((stderr_read, stderr_write))
            for handle, label in (
                (stdin_read, "stdin read end"),
                (stdout_write, "stdout write end"),
                (stderr_write, "stderr write end"),
            ):
                if not _kernel32.SetHandleInformation(
                    handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT
                ):
                    raise _last_error_error("SetHandleInformation", label)
            startup = _STARTUPINFOW()
            startup.cb = ctypes.sizeof(_STARTUPINFOW)
            startup.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
            startup.wShowWindow = SW_HIDE
            startup.hStdInput = _wt.HANDLE(stdin_read)
            startup.hStdOutput = _wt.HANDLE(stdout_write)
            startup.hStdError = _wt.HANDLE(stderr_write)
            info = _PROCESS_INFORMATION()
            line_buffer = ctypes.create_unicode_buffer(
                command_line
                if command_line is not None
                else subprocess.list2cmdline([command, *args])
            )
            created = _advapi32.CreateProcessAsUserW(
                self._token,
                None,
                line_buffer,
                None,
                None,
                True,
                CREATE_UNICODE_ENVIRONMENT,
                ctypes.cast(env_block, ctypes.c_void_p),
                cwd_path,
                ctypes.byref(startup),
                ctypes.byref(info),
            )
            if not created:
                raise _last_error_error(
                    "CreateProcessAsUserW", f"command: {command}, cwd: {cwd_path}"
                )
            process = ptr_address(info.hProcess)
            thread = ptr_address(info.hThread)
            if not process or not thread:
                raise AclSandboxUnavailable(
                    "CreateProcessAsUserW succeeded but returned null "
                    f"process/thread handles (pid {info.dwProcessId})"
                )
            pid = int(info.dwProcessId)
            for handle in (stdin_read, stdin_write, stdout_write, stderr_write):
                _close_best_effort(handle)
            pipes = [stdout_read, stderr_read]
            _close(thread, "confined child thread handle")
            thread = 0
            stdout_drain = _Drain(stdout_read)
            pipes.remove(stdout_read)
            stderr_drain = _Drain(stderr_read)
            pipes.remove(stderr_read)
            child = AclSandboxChild(
                pid=pid, process=process, stdout=stdout_drain, stderr=stderr_drain
            )
            process = 0
            return child
        except BaseException:
            _close_best_effort(process)
            _close_best_effort(thread)
            for handle in pipes:
                _close_best_effort(handle)
            raise


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise AclSandboxUnavailable(
            "the Windows ACL sandbox requires sys.platform == 'win32'"
        )


# --- public FFI primitives (DSH ffi.ts) -------------------------------------
#
# These are the small, independently testable building blocks the rest of this
# module (and the runner / spawn adapters) compose.  They are public because the
# ledger asks for the same callable surface DSH exports; every private helper
# below delegates to them instead of re-implementing a conversion.


def ffi_types() -> dict[str, Any]:
    """The ctypes types this module's Win32 records are packed with.

    Mirrors DSH's ``ffiTypes``: the pointer and pointer-to-pointer shapes a
    record needs before any OS call can be described.  Cached on the class
    objects themselves, so repeated calls are free.
    """
    _require_windows()
    return {
        "HANDLE": _wt.HANDLE,
        "DWORD": _wt.DWORD,
        "WORD": _wt.WORD,
        "BOOL": _wt.BOOL,
        "PVOID": ctypes.c_void_p,
        "PPVOID": ctypes.POINTER(ctypes.c_void_p),
        "OVERLAPPED": _OVERLAPPED,
        "STARTUPINFOW": _STARTUPINFOW,
        "PROCESS_INFORMATION": _PROCESS_INFORMATION,
    }


def ptr_address(value: Any) -> int:
    """Normalize a pointer/handle returned by ctypes to a Python int."""
    if value is None:
        return 0
    if isinstance(value, ctypes.c_void_p):
        return int(value.value or 0)
    return int(value)


#: Compatibility alias: the private name is what older call sites/tests use.
_ptr = ptr_address


def is_invalid_handle(value: int | None) -> bool:
    """Whether a Win32 handle is null or the INVALID_HANDLE_VALUE sentinels."""
    if value is None:
        return True
    return value in (0, -1, 2**64 - 1)


_is_invalid_handle = is_invalid_handle


def alloc_bytes(length: int) -> int:
    """Allocate a raw byte block with ``LocalAlloc(LPTR)`` (caller frees)."""
    _require_windows()
    memory = ptr_address(_kernel32.LocalAlloc(LPTR, max(1, int(length))))
    if not memory:
        raise _last_error_error("LocalAlloc", f"{length} byte(s)")
    return memory


def alloc_overlapped() -> int:
    """Allocate one zeroed x64 ``OVERLAPPED`` record (32 bytes).

    DSH allocates instead of passing NULL because its FFI crashes on a NULL
    ``OVERLAPPED``; the explicit zeroed allocation keeps the same code shape
    here and makes the caller-owned lifetime obvious.
    """
    return alloc_bytes(32)


def encode_uint32(slot: int, value: int) -> None:
    """Store an unsigned 32-bit value into an allocated native slot."""
    if not slot:
        raise ValueError("encode_uint32 requires an allocated slot pointer")
    if not 0 <= int(value) <= 0xFFFFFFFF:
        raise ValueError(f"encode_uint32 value out of range: {value!r}")
    ctypes.c_uint32.from_address(slot).value = int(value)


def _field_bytes(source: object) -> bytes | None:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    if isinstance(source, (ctypes.Array, ctypes.Structure)):
        return ctypes.string_at(ctypes.addressof(source), ctypes.sizeof(source))
    return None


def decode_ptr_at(buffer: object, offset: int) -> int | None:
    """Decode a pointer-valued field from a native record or byte buffer."""
    raw = _field_bytes(buffer)
    if raw is None:
        return None
    width = 8 if _POINTER_SIZE == 8 else 4
    if offset < 0 or offset + width > len(raw):
        return None
    value = struct.unpack_from("<Q" if width == 8 else "<I", raw, offset)[0]
    return value or None


def decode_uint8_at(pointer: object, offset: int) -> int:
    """Decode a uint8 field at a native pointer/buffer offset."""
    raw = _field_bytes(pointer)
    if raw is not None:
        return struct.unpack_from("<B", raw, offset)[0]
    return ctypes.c_uint8.from_address(int(pointer) + offset).value


def decode_uint16_at(pointer: object, offset: int) -> int:
    """Decode a uint16 field at a native pointer/buffer offset."""
    raw = _field_bytes(pointer)
    if raw is not None:
        return struct.unpack_from("<H", raw, offset)[0]
    return ctypes.c_uint16.from_address(int(pointer) + offset).value


def decode_uint32_at(pointer: object, offset: int) -> int:
    """Decode a uint32 field at a native pointer/buffer offset."""
    raw = _field_bytes(pointer)
    if raw is not None:
        return struct.unpack_from("<I", raw, offset)[0]
    return ctypes.c_uint32.from_address(int(pointer) + offset).value


def same_sid_at(
    left: object,
    left_offset: int,
    right: object,
    right_offset: int,
) -> bool:
    """Compare two in-memory SID records without allocating strings.

    Mirrors DSH ``sameSidAt``: revision, sub-authority count (bounded), the
    6-byte identifier authority and every sub-authority must match.  Accepts a
    live pointer or a byte buffer for either side.
    """
    if decode_uint8_at(left, left_offset) != decode_uint8_at(right, right_offset):
        return False
    left_count = decode_uint8_at(left, left_offset + 1)
    right_count = decode_uint8_at(right, right_offset + 1)
    if left_count != right_count or left_count > SID_MAX_SUB_AUTHORITIES:
        return False
    for index in range(6):
        if decode_uint8_at(left, left_offset + 2 + index) != decode_uint8_at(
            right, right_offset + 2 + index
        ):
            return False
    for index in range(left_count):
        if decode_uint32_at(left, left_offset + 8 + index * 4) != decode_uint32_at(
            right, right_offset + 8 + index * 4
        ):
            return False
    return True


def _local_alloc(size: int, label: str) -> int:
    """Allocate one OS block, naming the caller in the failure."""
    try:
        return alloc_bytes(size)
    except OSError as exc:
        raise _last_error_error("LocalAlloc", label) from exc


def _local_free(pointer: int | None, label: str) -> None:
    """Free one OS allocation; LocalFree returns NULL on success."""
    if not pointer:
        return
    result = ptr_address(_kernel32.LocalFree(ctypes.c_void_p(pointer)))
    if result:
        raise _last_error_error("LocalFree", label)


def _local_free_best_effort(pointer: int | None, label: str) -> None:
    """Free one OS allocation without masking the error being handled."""
    with suppress(Exception):  # cleanup must not mask the primary failure
        _local_free(pointer, label)


def free_sid_best_effort(
    pointer: int | None,
    label: str,
    failures: list[BaseException],
) -> None:
    """Free one optional SID while retaining a failure for sibling cleanup.

    DSH ``freeSidBestEffort``: every cleanup step must be attempted, and every
    failure reported, even when an earlier one threw.
    """
    if not pointer:
        return
    try:
        freed = ptr_address(_kernel32.LocalFree(ctypes.c_void_p(pointer)))
        if freed:
            raise _last_error_error("LocalFree", label)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        # reported via the failures list
        failures.append(exc)


def _close(handle: int | None, label: str) -> None:
    if not handle or is_invalid_handle(handle):
        return
    if not _kernel32.CloseHandle(handle):
        raise _last_error_error("CloseHandle", label)


def _close_best_effort(handle: int | None) -> None:
    if not handle or is_invalid_handle(handle):
        return
    with suppress(Exception):  # cleanup must not mask the primary failure
        _kernel32.CloseHandle(handle)


def _parse_sid(sid_text: str) -> int:
    slot = ctypes.c_void_p()
    if not _advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(slot)):
        raise _last_error_error("ConvertStringSidToSidW", sid_text)
    sid = ptr_address(slot)
    if not sid:
        raise _win32_error(
            "ConvertStringSidToSidW", ctypes.get_last_error(), f"null SID for {sid_text}"
        )
    return sid


def _sid_bytes(sid_ptr: int) -> bytes | None:
    length = _advapi32.GetLengthSid(ctypes.c_void_p(sid_ptr))
    if not length:
        return None
    return ctypes.string_at(sid_ptr, length)


def _caller_user_sid() -> int:
    """Copy the current user's SID out of the process token (caller frees).

    The returned SID is ``LocalAlloc``'d with ``CopySid`` so it outlives the
    token-information buffer.
    """
    token = open_current_process_token()
    try:
        needed = _wt.DWORD(0)
        _advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise _last_error_error("GetTokenInformation", "TokenUser size query")
        buffer = ctypes.create_string_buffer(needed.value)
        if not _advapi32.GetTokenInformation(
            token, TokenUser, ctypes.cast(buffer, ctypes.c_void_p),
            needed.value, ctypes.byref(needed),
        ):
            raise _last_error_error("GetTokenInformation", "TokenUser")
        # TOKEN_USER is one SID_AND_ATTRIBUTES at offset 0; its Sid is a
        # pointer into this buffer.
        source = decode_ptr_at(buffer, 0)
        if not source:
            raise _last_error_error("GetTokenInformation", "TokenUser SID pointer")
        length = _advapi32.GetLengthSid(ctypes.c_void_p(source))
        if not length:
            raise _last_error_error("GetLengthSid", "current user SID")
        copy = _local_alloc(length, "current user SID copy")
        if not _advapi32.CopySid(
            length, ctypes.c_void_p(copy), ctypes.c_void_p(source)
        ):
            _local_free(copy, "current user SID copy after CopySid failure")
            raise _last_error_error("CopySid", "current user SID")
        return copy
    finally:
        _close_best_effort(token)


def _caller_has_write_owner(path: str) -> bool:
    """Whether the current token can write the directory's owner/SACL.

    Setting a Low mandatory label writes the SACL, which requires
    ``WRITE_OWNER``; ownership alone implies only ``READ_CONTROL`` and
    ``WRITE_DAC``.  A real ``CreateFileW`` with ``FILE_WRITE_OWNER`` asks the
    same access check the label application will, without mutating anything.
    """
    handle = _ptr(_kernel32.CreateFileW(
        str(path),
        READ_CONTROL | FILE_WRITE_DAC | FILE_WRITE_OWNER,
        FILE_SHARE_READ | FILE_SHARE_WRITE | 0x00000004,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    ))
    if _is_invalid_handle(handle):
        return False
    _close_best_effort(handle)
    return True


def _has_direct_user_full_control(path: str, user_sid: int) -> bool:
    """Whether the DACL names the caller's user SID with an explicit F ACE."""
    current = read_current_security(path)
    try:
        return _has_exact_entry(
            current.old_acl,
            ACCESS_ALLOWED_ACE_TYPE,
            SUB_CONTAINERS_AND_OBJECTS_INHERIT,
            FILE_ALL_ACCESS,
            user_sid,
        )
    finally:
        current.release()


def ensure_caller_write_owner(path: str) -> bool:
    """Materialize the caller's owner right as an explicit Full-control ACE.

    A Low mandatory label lives in the SACL and can only be written with
    ``WRITE_OWNER`` -- ownership alone does not imply it.  DSH's contract is
    "the directory must be owned by the caller AND grant WRITE_OWNER"; this
    helper performs the same materialization the Wave 1 ACL layer did for the
    caller's own write right: it merges one Full-control ACE for the current
    user SID into the directory's current DACL.

    An explicit user ACE is required even when the object's default DACL
    carries ``OWNER RIGHTS (S-1-3-4):F``: Windows renders ``mkdtemp`` trees
    that way, and the child's pass-1 normal-SID check does not treat that
    placeholder as a write grant (measured: a restricted child was denied
    writes into such a directory although the caller could write it).

    It cannot widen access beyond what ownership already allows (the owner can
    always rewrite the DACL), and it never removes inherited ACEs.  Returns
    ``True`` when an ACE was added, ``False`` when the caller already holds an
    explicit Full-control ACE.  The sandbox calls it on every private temp
    directory it creates; callers supplying their own writable directories
    must ensure the same right (or call this first).
    """
    _require_windows()
    if not os.path.isdir(path):
        raise ValueError(f"ensure_caller_write_owner requires a directory: {path!r}")
    user_sid = _caller_user_sid()
    try:
        if _has_direct_user_full_control(path, user_sid) and _caller_has_write_owner(path):
            return False
        with with_path_lock(path):
            current = read_current_security(path)
            merge_and_apply(
                path,
                [build_explicit_access(user_sid, GRANT_ACCESS, FILE_ALL_ACCESS)],
                current.old_acl,
                LabelEdit("keep"),
                current.descriptor,
                "ensureCallerWriteOwner",
            )
    finally:
        _local_free(user_sid, "current user SID after owner materialization")
    return True


def _require_write_owner(path: str) -> None:
    """Fail before any DACL edit when the directory cannot take the label.

    Without this preflight the DACL merge would succeed and the label write
    would fail with ``ERROR_ACCESS_DENIED`` (5), leaving a half-applied grant.
    """
    if not _caller_has_write_owner(path):
        raise _win32_error(
            "CreateFileW",
            ERROR_ACCESS_DENIED,
            "the Low mandatory label needs WRITE_OWNER on the directory "
            "(owner-implicit rights are only READ_CONTROL and WRITE_DAC); "
            "call ensure_caller_write_owner() first",
        )


# --- token construction (port of token.ts) ----------------------------------


def open_current_process_token() -> int:
    """Open this process's primary token for ``CreateRestrictedToken``.

    DSH goes through a real ``OpenProcess`` handle because the
    ``GetCurrentProcess`` pseudo-handle is not addressable through koffi; in
    ctypes the pseudo-handle is usable directly, so this keeps the
    ``OpenProcess`` shape for parity but closes the process handle before
    returning (the token is independent).
    """
    _require_windows()
    process = _ptr(
        _kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, 0, os.getpid())
    )
    if not process:
        raise _last_error_error("OpenProcess", f"pid {os.getpid()}")
    slot = _wt.HANDLE()
    try:
        opened = _kernel32.OpenProcessToken(
            process,
            TOKEN_QUERY | TOKEN_DUPLICATE | TOKEN_ADJUST_DEFAULT | TOKEN_ASSIGN_PRIMARY,
            ctypes.byref(slot),
        )
        if not opened:
            raise _last_error_error("OpenProcessToken", f"pid {os.getpid()}")
    finally:
        _close(process, "OpenProcess process handle")
    token = _ptr(slot.value)
    if not token:
        raise _win32_error(
            "OpenProcessToken", ctypes.get_last_error(), "null token handle"
        )
    return token


def find_logon_sid(token: int) -> int:
    """Copy the token's logon-session SID (``S-1-5-5-x-y``, ``SE_GROUP_LOGON_ID``).

    The restricted token needs it for WinSta0/desktop and other per-logon
    objects; without it the child cannot initialize its console and dies with
    ``STATUS_DLL_INIT_FAILED``.  The returned SID is ``LocalAlloc``'d: the
    caller frees it with ``LocalFree``.
    """
    _require_windows()
    needed = _wt.DWORD(0)
    _advapi32.GetTokenInformation(token, TokenGroups, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise _last_error_error("GetTokenInformation", "TokenGroups size query")
    if needed.value < _TOKEN_GROUPS_OFFSET:
        raise _win32_error(
            "GetTokenInformation",
            ctypes.get_last_error(),
            f"implausible TokenGroups size {needed.value}",
        )
    buffer = ctypes.create_string_buffer(needed.value)
    if not _advapi32.GetTokenInformation(
        token, TokenGroups, ctypes.cast(buffer, ctypes.c_void_p),
        needed.value, ctypes.byref(needed),
    ):
        raise _last_error_error("GetTokenInformation", "TokenGroups")

    # TOKEN_GROUPS: DWORD GroupCount, then SID_AND_ATTRIBUTES[count] at the
    # pointer-aligned offset (4 on x86, 8 on x64 -- WordBlob of 4-byte DWORDs
    # followed by 8-byte-aligned records).
    count = decode_uint32_at(buffer, 0)
    for index in range(count):
        offset = _TOKEN_GROUPS_OFFSET + index * _SID_AND_ATTRIBUTES_SIZE
        if offset + _SID_AND_ATTRIBUTES_SIZE > len(buffer.raw):
            break
        sid_value = decode_ptr_at(buffer, offset)
        attributes = decode_uint32_at(buffer, offset + (8 if _POINTER_SIZE == 8 else 4))
        if not sid_value or (attributes & SE_GROUP_LOGON_ID) != SE_GROUP_LOGON_ID:
            continue
        length = _advapi32.GetLengthSid(ctypes.c_void_p(sid_value))
        if not length:
            raise _last_error_error("GetLengthSid", f"logon SID group {index}")
        copy = _local_alloc(length, f"logon SID copy (group {index})")
        if not _advapi32.CopySid(length, ctypes.c_void_p(copy), ctypes.c_void_p(sid_value)):
            _local_free(copy, "logon SID copy after CopySid failure")
            raise _last_error_error("CopySid", f"logon SID group {index}")
        return copy
    raise AclSandboxUnavailable(
        "CreateRestrictedToken prerequisite failed: no logon SID found among "
        f"{count} token groups"
    )


def make_well_known_sid(sid_type: int) -> int:
    """Create one well-known SID in a ``LocalAlloc``'d 68-byte buffer.

    The caller frees the returned pointer with ``LocalFree``.
    """
    _require_windows()
    sid = _local_alloc(SECURITY_MAX_SID_SIZE, f"well-known SID type {sid_type}")
    size = _wt.DWORD(SECURITY_MAX_SID_SIZE)
    try:
        if not _advapi32.CreateWellKnownSid(sid_type, None, sid, ctypes.byref(size)):
            raise _last_error_error("CreateWellKnownSid", f"type {sid_type}")
        if not _advapi32.IsValidSid(sid):
            raise _last_error_error("IsValidSid", f"CreateWellKnownSid type {sid_type}")
    except BaseException:
        _local_free(sid, "well-known SID after failure")
        raise
    return sid


def set_token_default_dacl_grant(token: int, sid: int) -> None:
    """Merge one full-access ACE for *sid* into the token's default DACL.

    Every NEW object the confined process creates without an explicit
    descriptor takes that default DACL.  The restricted token inherits the
    user's default DACL verbatim, which names no restricting SID: a new
    anonymous pipe or sync object would then fail the write-restricted
    pass-2 check at creation (``ERROR_ACCESS_DENIED``).  The merged ACE names
    a RESTRICTING SID, so new objects' own DACLs pass pass-2 while creation
    itself stays gated by the parent object's DACL.  Fails closed.
    """
    _require_windows()
    needed = _wt.DWORD(0)
    _advapi32.GetTokenInformation(token, TokenDefaultDacl, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise _last_error_error("GetTokenInformation", "TokenDefaultDacl size query")
    buffer = ctypes.create_string_buffer(needed.value)
    if not _advapi32.GetTokenInformation(
        token, TokenDefaultDacl, ctypes.cast(buffer, ctypes.c_void_p),
        needed.value, ctypes.byref(needed),
    ):
        raise _last_error_error("GetTokenInformation", "TokenDefaultDacl")
    current_dacl = decode_ptr_at(buffer, 0)
    if not current_dacl:
        raise AclSandboxUnavailable(
            "set_token_default_dacl_grant: the token carries no default DACL to extend"
        )
    entry = build_explicit_access(sid, GRANT_ACCESS, FILE_ALL_ACCESS)
    entries = (_EXPLICIT_ACCESS_W * 1)(entry)
    new_slot = ctypes.c_void_p()
    result = _advapi32.SetEntriesInAclW(
        1, entries, ctypes.c_void_p(current_dacl), ctypes.byref(new_slot)
    )
    if result != ERROR_SUCCESS:
        raise _win32_error("SetEntriesInAclW", result, "default DACL merge")
    new_dacl = _ptr(new_slot)
    if not new_dacl:
        raise _win32_error("SetEntriesInAclW", result, "null merged default DACL")
    # TOKEN_DEFAULT_DACL { PACL DefaultDacl; } is exactly the pointer;
    # SetTokenInformation copies the ACL before returning.
    info = _TOKEN_DEFAULT_DACL(ctypes.c_void_p(new_dacl))
    try:
        if not _advapi32.SetTokenInformation(
            token, TokenDefaultDacl, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise _last_error_error("SetTokenInformation", "TokenDefaultDacl")
    finally:
        _local_free(new_dacl, "default DACL merge result")


def restrict_token_integrity(token: int, low_label_sid: int) -> None:
    """Lower the restricted token to Low integrity (``S-1-16-4096``).

    The mandatory labels :func:`grant_write` applies are matched against this
    level; a token left at Medium would ignore them.  Requires
    ``TOKEN_ADJUST_DEFAULT`` and fails closed before any child is spawned.
    """
    _require_windows()
    sid_length = _advapi32.GetLengthSid(ctypes.c_void_p(low_label_sid))
    if not sid_length:
        raise _last_error_error("GetLengthSid", "Low integrity label SID")
    label = _TOKEN_MANDATORY_LABEL(
        ctypes.c_void_p(low_label_sid), SE_GROUP_INTEGRITY
    )
    if not _advapi32.SetTokenInformation(
        token, TokenIntegrityLevel, ctypes.byref(label), ctypes.sizeof(label)
    ):
        raise _last_error_error("SetTokenInformation", "TokenIntegrityLevel (Low)")


@dataclass(frozen=True)
class _RestrictingSidSet:
    world: int


def build_restricting_sids(sids: Sequence[int]) -> Any:
    """Pack ``SID_AND_ATTRIBUTES[len(sids)]`` for ``CreateRestrictedToken``.

    Attributes stay 0 (required); the pointer stride is the struct's own size,
    matching DSH ``buildRestrictingSids``.  Returning the typed array keeps it
    alive for the caller's Win32 call.
    """
    array = (_SID_AND_ATTRIBUTES * len(sids))()
    for index, sid in enumerate(sids):
        if not sid:
            raise ValueError(f"restricting SID at index {index} is null")
        array[index].Sid = ctypes.c_void_p(sid)
        array[index].Attributes = 0
    return array


def create_restricted_token(
    current_token: int,
    logon_sid: int,
    write_sids: Sequence[int],
    known: _RestrictingSidSet,
    mode: str,
) -> int:
    """Create the ``WRITE_RESTRICTED`` token with the mode-selected list.

    * ``read-only``       -- ``[logon SID, Everyone]``
    * ``workspace-write`` -- ``[logon SID, Everyone, *write SIDs]``

    The logon-SID + Everyone keep-alive group is shared by both modes: early
    DLL initialization dies with ``0xC0000142`` and CNG fails without them.
    The write SIDs join ONLY workspace-write, so a standing workspace ACE from
    an earlier workspace-write period stays INERT under read-only (the
    pass-2 check grants only what the restricting list carries).  Fails
    closed -- any failure throws, never spawns unrestricted.
    """
    _require_windows()
    if mode == "read-only":
        restricting = [logon_sid, known.world]
    elif mode == "workspace-write":
        if not write_sids:
            raise ValueError(
                "createRestrictedToken: workspace-write restricting list "
                "requires at least one write SID"
            )
        restricting = [logon_sid, known.world, *write_sids]
    else:
        raise ValueError(f"unknown sandbox mode: {mode!r}")

    array = build_restricting_sids(restricting)
    slot = _wt.HANDLE()
    created = _advapi32.CreateRestrictedToken(
        current_token,
        DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED,
        0, None,
        0, None,
        len(restricting),
        array,
        ctypes.byref(slot),
    )
    if not created:
        raise _last_error_error(
            "CreateRestrictedToken", f"restricting SIDs: {len(restricting)}"
        )
    token = _ptr(slot.value)
    if not token:
        raise _win32_error(
            "CreateRestrictedToken", ctypes.get_last_error(), "null token handle"
        )
    return token


# --- ACL editing (port of acl.ts) -------------------------------------------


def get_temp_path() -> str:
    """Resolve the current Windows temporary directory via ``GetTempPathW``."""
    _require_windows()
    buffer = ctypes.create_unicode_buffer(MAX_PATH + 1)
    length = _kernel32.GetTempPathW(MAX_PATH + 1, buffer)
    if not length:
        raise _last_error_error("GetTempPathW")
    if length > MAX_PATH:
        raise _win32_error(
            "GetTempPathW",
            ERROR_INSUFFICIENT_BUFFER,
            f"required {length} chars exceed the {MAX_PATH}-char buffer",
        )
    return buffer.value


#: Compatibility alias for the private spelling older call sites use.
_get_temp_path = get_temp_path


def lock_file_path(path: str) -> str:
    """One lock file per protected path.

    ``<GetTempPathW()>\\atlas-acl-locks\\<sha256(lowercased path)[:16]>.lock``.
    The lock root derives from ``GetTempPathW`` -- never from caller argv --
    and lowercasing maps Windows' case-insensitive spellings onto one lock.
    """
    _require_windows()
    digest = hashlib.sha256(path.lower().encode("utf-8")).hexdigest()[:16]
    return os.path.join(_get_temp_path(), "atlas-acl-locks", f"{digest}.lock")


@contextmanager
def with_path_lock(path: str) -> Iterator[None]:
    """Serialize the get-merge-set sequence for one directory.

    ``CreateFileW`` (``OPEN_ALWAYS``, shared read/write but NOT delete -- a
    deletable lock file could be removed and recreated under the holder),
    then a one-byte ``LockFileEx`` (exclusive, zeroed ``OVERLAPPED`` = offset 0
    on the synchronous handle), then ``UnlockFileEx`` + ``CloseHandle``.
    Fail-closed: an open/lock/unlock/close failure raises; an action failure
    still unlocks (best effort) and rethrows the original error.
    """
    _require_windows()
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError(f"with_path_lock requires an absolute path: {path!r}")
    lock_path = lock_file_path(path)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    handle = _ptr(_kernel32.CreateFileW(
        lock_path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None, OPEN_ALWAYS, 0, None,
    ))
    if _is_invalid_handle(handle):
        raise _last_error_error("CreateFileW", lock_path)
    overlapped_slot = alloc_overlapped()
    overlapped = ctypes.cast(overlapped_slot, ctypes.POINTER(_OVERLAPPED))
    locked = _kernel32.LockFileEx(
        handle, LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, overlapped
    )
    if not locked:
        code = ctypes.get_last_error()
        _close_best_effort(handle)
        _local_free_best_effort(overlapped_slot, "lock OVERLAPPED after LockFileEx failure")
        raise _win32_error("LockFileEx", code, lock_path)
    try:
        yield
    except BaseException:
        # Best-effort release: a cleanup failure must not mask the action's.
        _kernel32.UnlockFileEx(handle, 0, 1, 0, overlapped)
        _close_best_effort(handle)
        _local_free_best_effort(overlapped_slot, "lock OVERLAPPED after action failure")
        raise
    if not _kernel32.UnlockFileEx(handle, 0, 1, 0, overlapped):
        code = ctypes.get_last_error()
        _close_best_effort(handle)
        _local_free_best_effort(overlapped_slot, "lock OVERLAPPED after UnlockFileEx failure")
        raise _win32_error("UnlockFileEx", code, lock_path)
    if not _kernel32.CloseHandle(handle):
        _local_free_best_effort(overlapped_slot, "lock OVERLAPPED after CloseHandle failure")
        raise _last_error_error("CloseHandle", f"lock file {lock_path}")
    _local_free(overlapped_slot, "lock OVERLAPPED")


@dataclass
class CurrentSecurity:
    """One directory's current explicit DACL, mandatory label, and descriptor.

    Allocation contract: :attr:`old_acl` and :attr:`label_acl` sit INSIDE the
    :attr:`descriptor` allocation.  Only the descriptor may be ``LocalFree``'d,
    and it must not be freed before ``SetEntriesInAclW`` has consumed the ACL
    (freeing an ACL pointer directly corrupts the heap).  Call
    :meth:`release` exactly once.
    """

    old_acl: int | None
    label_acl: int | None
    descriptor: int | None
    path: str = ""

    def release(self) -> None:
        descriptor = self.descriptor
        self.old_acl = None
        self.label_acl = None
        self.descriptor = None
        _local_free(descriptor, f"security descriptor({self.path})")


def read_current_security(path: str) -> CurrentSecurity:
    """Read the directory's explicit DACL and mandatory label."""
    _require_windows()
    owner = ctypes.c_void_p()
    group = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = _advapi32.GetNamedSecurityInfoW(
        str(path),
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION | LABEL_SECURITY_INFORMATION,
        ctypes.byref(owner), ctypes.byref(group),
        ctypes.byref(dacl), ctypes.byref(sacl), ctypes.byref(descriptor),
    )
    if result != ERROR_SUCCESS:
        raise _win32_error("GetNamedSecurityInfoW", result, path)
    return CurrentSecurity(
        old_acl=_ptr(dacl.value) or None,
        label_acl=_ptr(sacl.value) or None,
        descriptor=_ptr(descriptor.value) or None,
        path=str(path),
    )


def build_explicit_access(
    sid_ptr: int,
    mode: int,
    permissions: int,
    inheritance: int = SUB_CONTAINERS_AND_OBJECTS_INHERIT,
) -> _EXPLICIT_ACCESS_W:
    """Pack one ``EXPLICIT_ACCESS_W`` naming *sid_ptr* as its trustee.

    ``permissions`` is the access mask; ``REVOKE_ACCESS`` passes 0 and removes
    every ACE for the trustee.  Inheritance defaults to child containers and
    objects; the ambient-delete deny narrows it to containers because
    ``FILE_DELETE_CHILD`` is meaningless on a file and its bit would otherwise
    spread through every file's inherited mask.
    """
    _require_windows()
    entry = _EXPLICIT_ACCESS_W()
    entry.grfAccessPermissions = permissions
    entry.grfAccessMode = mode
    entry.grfInheritance = inheritance
    entry.Trustee.pMultipleTrustee = None
    entry.Trustee.MultipleTrusteeOperation = NO_MULTIPLE_TRUSTEE
    entry.Trustee.TrusteeForm = TRUSTEE_IS_SID
    entry.Trustee.TrusteeType = TRUSTEE_IS_UNKNOWN
    entry.Trustee.ptstrName = ctypes.c_void_p(sid_ptr)
    return entry


def build_low_label_acl(low_label_sid: int) -> int:
    """Build the Low no-write-up mandatory label ACL (caller ``LocalFree``'s).

    One ``SYSTEM_MANDATORY_LABEL_ACE`` naming *low_label_sid* with the
    no-write-up policy, inheriting to subcontainers and objects so later
    children carry the same label.  Every Win32 call is checked and a
    half-built ACL is released before the error is thrown.
    """
    _require_windows()
    sid_length = _advapi32.GetLengthSid(ctypes.c_void_p(low_label_sid))
    if not sid_length:
        raise _last_error_error("GetLengthSid", "Low mandatory label SID")
    acl_length = ACL_HEADER_SIZE + MANDATORY_ACE_OVERHEAD + sid_length
    acl = _local_alloc(acl_length, "Low mandatory label ACL")
    try:
        if not _advapi32.InitializeAcl(acl, acl_length, ACL_REVISION):
            raise _last_error_error("InitializeAcl", "Low mandatory label ACL")
        if not _advapi32.AddMandatoryAce(
            acl,
            ACL_REVISION,
            SUB_CONTAINERS_AND_OBJECTS_INHERIT,
            SYSTEM_MANDATORY_LABEL_NO_WRITE_UP,
            ctypes.c_void_p(low_label_sid),
        ):
            raise _last_error_error("AddMandatoryAce", "Low mandatory label ACL")
    except BaseException:
        _local_free(acl, "Low mandatory label ACL after failure")
        raise
    return acl


def acl_bytes(acl: int | bytes | None) -> bytes | None:
    """Read a live ACL's bytes after validating its header.

    A malformed header reads as ``None`` so the caller falls back to the
    merge-apply path, which owns the robust failure handling.  A byte buffer is
    accepted as-is (tests and host implementations that decode an SDDL blob),
    which keeps :func:`has_exact_entry` usable without a Win32 allocation.
    """
    if not acl:
        return None
    if isinstance(acl, (bytes, bytearray)):
        return bytes(acl)
    header = ctypes.string_at(acl, ACL_HEADER_SIZE)
    acl_size = decode_uint16_at(header, 2)
    if acl_size < ACL_HEADER_SIZE or acl_size > MAXIMUM_ALLOWED_SDDL_ACL_SIZE:
        return None
    return ctypes.string_at(acl, acl_size)


#: Compatibility aliases for the private spellings older call sites use.
_acl_bytes = acl_bytes


def _iter_aces(raw: bytes) -> Iterator[tuple[int, int]]:
    """Yield ``(offset, size)`` for every well-formed ACE in a raw ACL."""
    acl_size = decode_uint16_at(raw, 2)
    ace_count = decode_uint16_at(raw, 4)
    offset = ACL_HEADER_SIZE
    for _ in range(ace_count):
        if offset + 4 > len(raw) or offset + 4 > acl_size:
            return
        ace_size = decode_uint16_at(raw, offset + 2)
        if ace_size < 8 or offset + ace_size > acl_size or offset + ace_size > len(raw):
            return
        yield offset, ace_size
        offset += ace_size


def _same_sid_at(raw: bytes, offset: int, sid_ptr: int) -> bool:
    """Compare the inline SID at *offset* with a live SID, field-for-field.

    The ACE's SID is INLINE (embedded after the 4-byte mask -- there is no
    pointer to read).  ``same_sid_at`` compares revision, authority and every
    sub-authority without allocating strings and cannot read past either
    buffer.
    """
    sid = _sid_bytes(sid_ptr)
    if sid is None or offset + len(sid) > len(raw):
        return False
    return same_sid_at(raw, offset, sid, 0)


def has_exact_entry(
    acl: int | bytes | None,
    ace_type: int,
    inheritance: int,
    mask: int,
    sid_ptr: int,
) -> bool:
    """Whether *acl* carries the exact ACE shape (type/inheritance/mask/SID)."""
    raw = acl_bytes(acl)
    if raw is None:
        return False
    for offset, _size in _iter_aces(raw):
        if (
            raw[offset] == ace_type
            and raw[offset + 1] == inheritance
            and decode_uint32_at(raw, offset + 4) == mask
            and _same_sid_at(raw, offset + 8, sid_ptr)
        ):
            return True
    return False


#: Compatibility alias: ``has_exact_grant`` and older call sites share it.
_has_exact_entry = has_exact_entry


def has_exact_grant(old_acl: int | None, sid_ptr: int) -> bool:
    """Whether the DACL already carries the exact write grant this module adds."""
    return _has_exact_entry(
        old_acl, ACCESS_ALLOWED_ACE_TYPE, SUB_CONTAINERS_AND_OBJECTS_INHERIT,
        GRANT_MASK, sid_ptr,
    )


def has_exact_deny(old_acl: int | None, world_sid: int) -> bool:
    """Whether the DACL already carries the exact ambient-delete deny."""
    return _has_exact_entry(
        old_acl, ACCESS_DENIED_ACE_TYPE, CONTAINER_INHERIT_ACE,
        FILE_DELETE_CHILD, world_sid,
    )


def has_exact_label(label_acl: int | None, low_label_sid: int) -> bool:
    """Whether the label ACL already carries the exact Low no-write-up label."""
    return _has_exact_entry(
        label_acl, SYSTEM_MANDATORY_LABEL_ACE_TYPE,
        SUB_CONTAINERS_AND_OBJECTS_INHERIT,
        SYSTEM_MANDATORY_LABEL_NO_WRITE_UP, low_label_sid,
    )


def _has_any_ace_for_sid(acl: int | None, sid_ptr: int) -> bool:
    """Whether the DACL carries ANY ACE naming *sid_ptr* (allow, deny, ...)."""
    raw = _acl_bytes(acl)
    if raw is None:
        return False
    for offset, _size in _iter_aces(raw):
        ace_type = raw[offset]
        if ace_type not in (
            ACCESS_ALLOWED_ACE_TYPE,
            ACCESS_DENIED_ACE_TYPE,
            SYSTEM_MANDATORY_LABEL_ACE_TYPE,
        ):
            # Object ACEs put object GUIDs before the SID; a malformed-looking
            # entry must force the revoke path rather than risk a skip.
            return True
        if _same_sid_at(raw, offset + 8, sid_ptr):
            return True
    return False


def has_foreign_grant(old_acl: int | None, sid_ptr: int) -> bool:
    """Whether another capability SID's grant stands on this DACL.

    A revoke must leave the shared Low label in place when this is true, or
    the remaining grant's child loses its write authority.
    """
    raw = _acl_bytes(old_acl)
    if raw is None:
        return False
    for offset, _size in _iter_aces(raw):
        if (
            raw[offset] == ACCESS_ALLOWED_ACE_TYPE
            and decode_uint32_at(raw, offset + 4) == GRANT_MASK
            and not _same_sid_at(raw, offset + 8, sid_ptr)
        ):
            return True
    return False


@dataclass(frozen=True)
class LabelEdit:
    """The mandatory-label half of an apply: set, clear, or leave untouched.

    ``clear`` is what a revoke does when the directory carries no other
    capability grant; ``keep`` is what it does while another grant still
    relies on the shared Low level.
    """

    kind: str
    acl: int | None = None  # only for kind == "apply"

    def __post_init__(self) -> None:
        if self.kind not in ("apply", "clear", "keep"):
            raise ValueError(f"unknown label edit kind: {self.kind!r}")
        if self.kind == "apply" and not self.acl:
            raise ValueError("LabelEdit(apply) requires an ACL pointer")


def merge_and_apply(
    path: str,
    entries: Sequence[_EXPLICIT_ACCESS_W],
    old_acl: int | None,
    label_edit: LabelEdit,
    descriptor: int | None,
    label: str,
) -> None:
    """Merge *entries* into *old_acl*, then apply DACL + label in one call.

    ``old_acl=None`` means the directory carries no explicit DACL;
    ``SetEntriesInAclW`` builds one from scratch.  The descriptor (which owns
    *old_acl*) is freed before the apply because it is dead after the merge;
    every allocation this call owns is freed and checked.  Inherited ACEs are
    never dropped: the merge is always against the read DACL and
    ``SetNamedSecurityInfoW`` receives only ``DACL_SECURITY_INFORMATION``
    (plus the label), never a protected-DACL flag.
    """
    _require_windows()
    if not entries:
        raise ValueError("merge_and_apply requires at least one EXPLICIT_ACCESS_W")
    array = (_EXPLICIT_ACCESS_W * len(entries))(*entries)
    new_slot = ctypes.c_void_p()
    merge_result = _advapi32.SetEntriesInAclW(
        len(entries), array,
        ctypes.c_void_p(old_acl) if old_acl else None,
        ctypes.byref(new_slot),
    )
    if merge_result != ERROR_SUCCESS:
        _local_free_best_effort(descriptor, f"{label}({path}) descriptor after merge failure")
        if label_edit.kind == "apply":
            _local_free_best_effort(
                label_edit.acl, f"{label}({path}) label ACL after merge failure"
            )
        raise _win32_error("SetEntriesInAclW", merge_result, f"{label}({path})")
    new_acl = _ptr(new_slot.value)
    if not new_acl:
        _local_free_best_effort(descriptor, f"{label}({path}) descriptor after null ACL")
        if label_edit.kind == "apply":
            _local_free_best_effort(
                label_edit.acl, f"{label}({path}) label ACL after null ACL"
            )
        raise _win32_error(
            "SetEntriesInAclW",
            ctypes.get_last_error(),
            f"{label}({path}): null new ACL",
        )

    # The descriptor block (old_acl included) is dead after the merge -- free
    # it before applying, exactly like the verified POC.
    descriptor_error: OSError | None = None
    if descriptor:
        try:
            _local_free(descriptor, f"{label}({path}) descriptor")
        except OSError as exc:  # noqa: PERF203 - reported after the apply
            descriptor_error = exc

    information = DACL_SECURITY_INFORMATION
    if label_edit.kind != "keep":
        information |= LABEL_SECURITY_INFORMATION
    apply_result = _advapi32.SetNamedSecurityInfoW(
        str(path),
        SE_FILE_OBJECT,
        information,
        None, None,
        ctypes.c_void_p(new_acl),
        ctypes.c_void_p(label_edit.acl) if label_edit.kind == "apply" else None,
    )
    cleanup_errors: list[OSError] = []
    for pointer, detail in (
        (new_acl, f"{label}({path}) new ACL"),
        (label_edit.acl if label_edit.kind == "apply" else None,
         f"{label}({path}) label ACL"),
    ):
        try:
            _local_free(pointer, detail)
        except OSError as exc:  # noqa: PERF203 - every allocation is released
            cleanup_errors.append(exc)
    if apply_result != ERROR_SUCCESS:
        raise _win32_error("SetNamedSecurityInfoW", apply_result, f"{label}({path})")
    if descriptor_error is not None:
        raise descriptor_error
    if cleanup_errors:
        raise cleanup_errors[0]


def grant_write(
    path: str,
    sid_ptr: int,
    low_label_sid: int,
    world_sid: int,
) -> None:
    """Grant *sid_ptr* write access on *path* plus deny and Low label.

    One merge applies three edits: the capability-SID allow ACE
    (``GRANT_MASK``, OI|CI), a Deny ACE removing the world SID's ambient
    ``FILE_DELETE_CHILD`` (container inheritance only), and the Low no-write-up
    label.  Idempotent: an already-standing exact ACE + deny + label skips the
    apply, which would otherwise re-propagate the identical descriptor across
    the whole tree (minutes on large workspaces).
    """
    _require_windows()
    with with_path_lock(path):
        # Fail before mutating anything: the label write needs WRITE_OWNER.
        _require_write_owner(path)
        current = read_current_security(path)
        if (
            current.old_acl is not None
            and current.label_acl is not None
            and has_exact_grant(current.old_acl, sid_ptr)
            and has_exact_deny(current.old_acl, world_sid)
            and has_exact_label(current.label_acl, low_label_sid)
        ):
            # The exact ACE, deny, and label stand: releasing the descriptor is
            # the whole operation.
            current.release()
            return
        try:
            label_acl = build_low_label_acl(low_label_sid)
        except BaseException:
            current.release()
            raise
        merge_and_apply(
            path,
            [
                build_explicit_access(
                    world_sid, DENY_ACCESS, FILE_DELETE_CHILD, CONTAINER_INHERIT_ACE
                ),
                build_explicit_access(sid_ptr, GRANT_ACCESS, GRANT_MASK),
            ],
            current.old_acl,
            LabelEdit("apply", label_acl),
            current.descriptor,
            "grantWrite",
        )


def revoke_write(path: str, sid_ptr: int) -> bool:
    """Remove every ACE for *sid_ptr* from the directory DACL.

    A ``REVOKE_ACCESS`` merge preserves other entries.  The shared Low label
    is cleared only when no other capability grant remains (two grants may
    target one directory).  Returns whether an ACE removal was attempted
    (``False`` when the directory carries no DACL at all).
    """
    _require_windows()
    with with_path_lock(path):
        current = read_current_security(path)
        if current.old_acl is None:
            current.release()
            return False
        if not _has_any_ace_for_sid(current.old_acl, sid_ptr):
            # Nothing names this SID: revoking is a no-op merge, and skipping
            # it keeps a cleanup after a failed add from requiring WRITE_OWNER
            # it may not have.
            current.release()
            return False
        keep_label = has_foreign_grant(current.old_acl, sid_ptr)
        if not keep_label:
            # The shared label is being cleared: that writes the SACL and
            # needs WRITE_OWNER, so fail before any DACL mutation.
            try:
                _require_write_owner(path)
            except BaseException:
                current.release()
                raise
        label_edit = LabelEdit("keep") if keep_label else LabelEdit("clear")
        merge_and_apply(
            path,
            [build_explicit_access(sid_ptr, REVOKE_ACCESS, 0)],
            current.old_acl,
            label_edit,
            current.descriptor,
            "revokeWrite",
        )
        return True


# --- grant lifecycle (port of grant.ts) -------------------------------------


class AclWriteGrant:
    """One write SID's provider-lifetime grant materialization.

    Holds the parsed SID pointers plus every directory whose DACL carries its
    ACE.  Workspace paths are added STANDING (their security-descriptor edits
    are the cross-session reuse cache and outlive the grant -- ``dispose``
    skips revoking them, or the next provision would re-propagate the whole
    tree); temp paths are revocable (an inheritable ACE must not outlive its
    session's temp directory).  ``dispose`` revokes the revocable paths and
    frees every SID; it is idempotent.
    """

    def __init__(
        self,
        *,
        _sid_ptr: int,
        _low_label_sid: int,
        _world_sid: int,
        write_sid: str,
    ) -> None:
        self.write_sid = write_sid
        self._sid_ptr = _sid_ptr
        self._low_label_sid = _low_label_sid
        self._world_sid = _world_sid
        self._revocable_paths: list[str] = []
        self._standing_paths: list[str] = []
        self._disposed = False

    @classmethod
    def create(cls, write_sid: str) -> AclWriteGrant:
        """Parse *write_sid* and create the Low/world SIDs the grants use.

        Fail-closed: any failure throws with nothing granted.  The write SID is
        ``S-1-4-x-y`` (workspace) or ``S-1-4-x-y-1`` (private temp).
        """
        _require_windows()
        if not isinstance(write_sid, str) or not write_sid:
            raise ValueError("AclWriteGrant.create requires a SID string")
        sid_ptr = _parse_sid(write_sid)
        low_label_sid = None
        world_sid = None
        try:
            low_label_sid = make_well_known_sid(WinLowLabelSid)
            world_sid = make_well_known_sid(WinWorldSid)
            return cls(
                _sid_ptr=sid_ptr,
                _low_label_sid=low_label_sid,
                _world_sid=world_sid,
                write_sid=write_sid,
            )
        except BaseException:
            if low_label_sid:
                _local_free(low_label_sid, "Low label SID after create failure")
            _local_free(sid_ptr, "write SID after create failure")
            raise

    def add(self, path: str, standing: bool = False) -> None:
        """Grant the ACE + deny + Low label on one directory.

        The path is recorded BEFORE the grant: a post-apply throw (a
        ``LocalFree`` failure after ``SetNamedSecurityInfoW`` succeeded) must
        still revoke it, and revoking an ungranted path is a no-op merge.
        Callers treat a throw as a failed materialization and dispose the
        instance to revoke the paths granted so far.
        """
        if self._disposed:
            raise RuntimeError("AclWriteGrant is disposed")
        if not isinstance(path, str) or not os.path.isdir(path):
            raise ValueError(f"AclWriteGrant.add requires an existing directory: {path!r}")
        target = self._standing_paths if standing else self._revocable_paths
        target.append(path)
        grant_write(path, self._sid_ptr, self._low_label_sid, self._world_sid)

    @property
    def paths(self) -> tuple[str, ...]:
        """Every directory currently carrying the grant, standing first."""
        return (*self._standing_paths, *self._revocable_paths)

    def dispose(self) -> None:
        """Revoke every revocable grant, free the SIDs, and report failures.

        Standing security-descriptor edits stay (the reuse cache).  Idempotent:
        a second call does nothing.  Every cleanup step is attempted; failures
        raise :class:`AclCleanupError` after the state is cleared.
        """
        if self._disposed:
            return
        self._disposed = True
        failures: list[BaseException] = []
        for path in self._revocable_paths:
            try:
                revoke_write(path, self._sid_ptr)
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                # every step is attempted
                failures.append(exc)
        for label, pointer in (
            ("write SID", self._sid_ptr),
            ("Low label SID", self._low_label_sid),
            ("world SID", self._world_sid),
        ):
            try:
                _local_free(pointer, label)
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                failures.append(exc)
        self._sid_ptr = self._low_label_sid = self._world_sid = 0
        self._revocable_paths = []
        self._standing_paths = []
        if failures:
            raise AclCleanupError(
                f"AclWriteGrant dispose completed with {len(failures)} cleanup failure(s)",
                failures,
            )


# --- sandbox lifecycle (port of index.ts) -----------------------------------

_UNSET: Any = object()


@dataclass(frozen=True)
class AclSandboxChildResult:
    """A settled confined child: captured stdio and its exit code."""

    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False


class _Drain:
    """One background pipe reader (anonymous-pipe read end -> bytes)."""

    def __init__(self, handle: int) -> None:
        self._handle = handle
        self._chunks: list[bytes] = []
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        buffer = ctypes.create_string_buffer(65536)
        try:
            while True:
                read = _wt.DWORD(0)
                ok = _kernel32.ReadFile(
                    self._handle, ctypes.cast(buffer, ctypes.c_void_p),
                    len(buffer), ctypes.byref(read), None,
                )
                if not ok:
                    code = ctypes.get_last_error()
                    if code in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                        return
                    raise _win32_error("ReadFile", code, "pipe drain")
                if read.value == 0:
                    return
                self._chunks.append(buffer.raw[: read.value])
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
            # reported by result()
            self._error = exc
        finally:
            _close_best_effort(self._handle)

    def result(self) -> bytes:
        self._thread.join()
        if self._error is not None:
            raise self._error
        return b"".join(self._chunks)


class AclSandboxChild:
    """A running confined child: its pid and a blocking ``wait``."""

    def __init__(
        self,
        *,
        pid: int,
        process: int,
        stdout: _Drain | None,
        stderr: _Drain | None,
        job: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self.pid = pid
        self._process = process
        self._stdout = stdout
        self._stderr = stderr
        self._job = job or 0
        self._default_timeout = timeout
        self._result: AclSandboxChildResult | None = None

    def wait(self, timeout: float | None = None) -> AclSandboxChildResult:
        """Wait for the child and return captured stdio plus the exit code.

        ``timeout`` is a wall-clock ceiling in seconds; on expiry the child is
        terminated and ``timed_out`` is reported rather than hidden.  For an
        inherited-stdio child the tree is contained by the kill-on-close Job,
        so terminating the direct child closes the Job and takes its children
        with it; a piped child is not job-contained (documented boundary).
        """
        if self._result is not None:
            return self._result
        if timeout is None:
            timeout = self._default_timeout
        try:
            settled = wait_for_exit(win32_sync(), self._process, timeout)
        except BaseException:
            self._process = 0
            self._close_job()
            raise
        self._process = 0
        self._close_job()
        self._result = AclSandboxChildResult(
            stdout=self._stdout.result() if self._stdout is not None else b"",
            stderr=self._stderr.result() if self._stderr is not None else b"",
            exit_code=settled.exit_code,
            timed_out=settled.timed_out,
        )
        return self._result

    def _close_job(self) -> None:
        if not self._job:
            return
        job, self._job = self._job, 0
        _close_best_effort(job)


def _encode_environment(env: Mapping[str, str]) -> ctypes.Array[Any]:
    entries = sorted(env.items(), key=lambda item: item[0].upper())
    body = "\x00".join(f"{key}={value}" for key, value in entries) + "\x00\x00"
    return ctypes.create_unicode_buffer(body)


class AclSandbox:
    """One write-restricted sandbox instance: token + grants + spawn + dispose.

    ``init()`` is fail-closed: any Win32 failure revokes the revocable (temp)
    grants, removes any temp directory it created, frees every allocation, and
    raises.  ``dispose()`` revokes the temp grants, removes its own temp
    directory, frees the SIDs, closes the token, and reports every cleanup
    failure; the standing workspace ACEs stay (the cross-instance reuse cache).
    With ``manage_dacls=False`` the caller owns the grants (the seam's grant
    reuse): init applies none and dispose revokes none.
    """

    def __init__(
        self,
        *,
        writable_dirs: Sequence[str],
        mode: str,
        temp_dir: str | None | Any = _UNSET,
        temp_parent: str | None = None,
        write_sid: str | None = None,
        temp_write_sid: str | None = None,
        manage_dacls: bool = True,
    ) -> None:
        if not IS_WINDOWS:
            # Construction is pure validation, but nothing here is usable off
            # Windows; fail at the boundary rather than at the first Win32 call.
            raise AclSandboxUnavailable(
                "AclSandbox requires sys.platform == 'win32'"
            )
        if mode not in ("read-only", "workspace-write"):
            raise ValueError(f"unknown sandbox mode: {mode!r}")
        self.mode = mode
        self.manage_dacls = manage_dacls
        resolved: list[str] = []
        for directory in writable_dirs:
            absolute = os.path.abspath(os.fspath(directory))
            require_directory("AclSandbox writable dir", absolute)
            resolved.append(absolute)
        self.writable_dirs = tuple(resolved)
        self.write_sid = write_sid
        self.temp_write_sid = temp_write_sid
        self._temp_dir_option = temp_dir
        self._temp_parent = temp_parent

        if mode == "workspace-write" and write_sid is None:
            raise ValueError(
                "AclSandbox workspace-write requires a write SID -- derive it "
                "from the workspace via workspace_write_sid()"
            )
        if mode == "read-only" and (
            (temp_dir is not _UNSET and temp_dir is not None) or temp_parent is not None
            or write_sid is not None or temp_write_sid is not None
        ):
            raise ValueError("AclSandbox read-only does not accept temp grants or write SIDs")
        if mode == "workspace-write" and temp_dir is _UNSET and temp_parent is None:
            raise ValueError(
                "AclSandbox workspace-write requires an explicit private temp "
                "directory (or temp_dir=None, or temp_parent=...) "
            )
        if temp_dir is not _UNSET and temp_dir is not None and temp_parent is not None:
            raise ValueError("AclSandbox accepts temp_dir or temp_parent, not both")
        if temp_dir is None and temp_parent is not None:
            raise ValueError("AclSandbox temp_dir=None conflicts with temp_parent")
        if write_sid is not None and temp_write_sid == write_sid:
            raise ValueError("AclSandbox workspace and temp write SIDs must be distinct")
        if (
            mode == "workspace-write"
            and temp_dir is not _UNSET
            and temp_dir is not None
            and not temp_write_sid
        ):
            raise ValueError(
                "AclSandbox workspace-write with temp requires a temp write SID "
                "-- derive it via temp_write_sid()"
            )
        if (temp_dir is None or temp_dir is _UNSET) and temp_parent is None and temp_write_sid:
            raise ValueError("AclSandbox temp write SID requires a temp directory")
        if temp_dir is not _UNSET and temp_dir is not None:
            require_directory("AclSandbox temp dir", os.path.abspath(os.fspath(temp_dir)))
            assert_private_temp_disjoint(self.writable_dirs, temp_dir)
        if temp_parent is not None:
            require_directory("AclSandbox temp parent", os.path.abspath(os.fspath(temp_parent)))
            for writable in self.writable_dirs:
                assert_temp_root_outside_workspace(writable, temp_parent)

        self._temp_dir_resolved: str | None = None
        self._owned_temp = False
        self._token = 0
        self._write_sid_ptr = 0
        self._temp_sid_ptr = 0
        self._sid_allocations: list[int] = []
        self._granted_paths: list[tuple[str, int]] = []
        self._initialized = False

    @property
    def temp_dir(self) -> str | None:
        """The resolved private temp directory (``None`` when disabled)."""
        return self._temp_dir_resolved

    # -- lifecycle ---------------------------------------------------------

    def init(self) -> None:
        """Create the restricted token and apply the capability-SID grants.

        Once per instance.  Every step is fail-closed; cleanup failures are
        appended to the raised error rather than replacing it.
        """
        _require_windows()
        if self._initialized:
            raise RuntimeError("AclSandbox is already initialized")
        current_token = 0
        restricted_token = 0
        try:
            current_token = open_current_process_token()
            if self.write_sid is not None:
                self._write_sid_ptr = _parse_sid(self.write_sid)
            if self.temp_write_sid is not None:
                self._temp_sid_ptr = _parse_sid(self.temp_write_sid)

            temp_dir = self._resolve_temp_dir()
            self._temp_dir_resolved = temp_dir
            if temp_dir is not None:
                assert_private_temp_disjoint(self.writable_dirs, temp_dir)

            low_label_sid = make_well_known_sid(WinLowLabelSid)
            world_sid = make_well_known_sid(WinWorldSid)
            self._sid_allocations.extend((low_label_sid, world_sid))

            if self.manage_dacls and self._write_sid_ptr:
                for path in self.writable_dirs:
                    grant_write(path, self._write_sid_ptr, low_label_sid, world_sid)
                if temp_dir is not None and self._temp_sid_ptr:
                    # Record BEFORE granting: grant_write can throw after a
                    # successful apply (a LocalFree failure), and the
                    # fail-closed catch must still revoke that path.
                    self._granted_paths.append((temp_dir, self._temp_sid_ptr))
                    grant_write(temp_dir, self._temp_sid_ptr, low_label_sid, world_sid)

            logon_sid = find_logon_sid(current_token)
            self._sid_allocations.append(logon_sid)
            write_sids = [
                sid for sid in (self._write_sid_ptr, self._temp_sid_ptr) if sid
            ]
            restricted_token = create_restricted_token(
                current_token,
                logon_sid,
                write_sids,
                _RestrictingSidSet(world=world_sid),
                self.mode,
            )
            restrict_token_integrity(restricted_token, low_label_sid)
            # New objects the confined process creates take the token default
            # DACL; name the private temp SID when present, otherwise the
            # workspace SID (or Everyone under read-only), so pipe/sync-object
            # creation passes pass-2 without widening any parent directory.
            set_token_default_dacl_grant(
                restricted_token,
                self._temp_sid_ptr or self._write_sid_ptr or world_sid,
            )
            _close(current_token, "current process token")
            current_token = 0
            self._token = restricted_token
            restricted_token = 0
            self._initialized = True
        except BaseException as exc:
            self._cleanup_after_failed_init(current_token, restricted_token, exc)
            raise

    def _resolve_temp_dir(self) -> str | None:
        if self._temp_dir_option is not _UNSET:
            if self._temp_dir_option is None:
                return None
            resolved = os.path.abspath(os.fspath(self._temp_dir_option))
            self._temp_dir_resolved = resolved
            return resolved
        if self._temp_parent is not None:
            parent = os.path.abspath(os.fspath(self._temp_parent))
            created = tempfile.mkdtemp(prefix="atlas-acl-", dir=parent)
            # Record it before anything can throw below: the fail-closed path
            # removes every temp directory this instance created.
            self._owned_temp = True
            self._temp_dir_resolved = created
            # The Low label needs WRITE_OWNER; a fresh mkdtemp dir inherits the
            # parent's DACL (Authenticated Users:Modify under a user tree, no
            # WRITE_OWNER), so materialize the owner right before granting.
            ensure_caller_write_owner(created)
            if self._temp_sid_ptr == 0:
                self.temp_write_sid = temp_write_sid(os.path.realpath(created))
                self._temp_sid_ptr = _parse_sid(self.temp_write_sid)
            return created
        return None

    def _cleanup_after_failed_init(
        self, current_token: int, restricted_token: int, primary: BaseException
    ) -> None:
        failures: list[BaseException] = []
        _close_best_effort(current_token)
        _close_best_effort(restricted_token)
        for path, sid in self._granted_paths:
            try:
                revoke_write(path, sid)
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                failures.append(exc)
        for label, pointer in (
            ("workspace write SID", self._write_sid_ptr),
            ("temp write SID", self._temp_sid_ptr),
        ):
            free_sid_best_effort(pointer, label, failures)
        for pointer in self._sid_allocations:
            free_sid_best_effort(pointer, "init SID allocation", failures)
        self._remove_owned_temp(failures)
        self._token = 0
        self._write_sid_ptr = self._temp_sid_ptr = 0
        self._sid_allocations = []
        self._granted_paths = []
        self._temp_dir_resolved = None
        self._initialized = False
        if failures:
            raise AclCleanupError(
                f"AclSandbox init failed and {len(failures)} cleanup "
                "operation(s) also failed",
                [primary, *failures],
            ) from primary

    def _remove_owned_temp(self, failures: list[BaseException]) -> None:
        if not self._owned_temp:
            return
        self._owned_temp = False
        directory = self._temp_dir_resolved
        if not directory:
            return
        try:
            _rmtree(directory)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
            failures.append(exc)

    # -- spawn -------------------------------------------------------------

    def spawn(
        self,
        command: str,
        args: Sequence[str] = (),
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        command_line: str | None = None,
        stdio: str = "pipe",
    ) -> AclSandboxChild:
        """Spawn one child under the restricted token.

        ``stdio="pipe"`` (default) captures stdout/stderr through anonymous
        pipes.  ``stdio="inherit"`` spawns into a kill-on-close Job with the
        caller's stdio inherited -- the runner's shape, used by
        :func:`spawn_sandboxed_inherited`; the returned child's captured
        stdio is empty and its ``job`` handle is owned by the child record.

        TMP/TEMP default to the sandbox's private temp directory (the runner's
        behavior): the ambient temp root is never granted implicitly, so a
        child that needs temp writes must be pointed at the granted directory.
        The child is never created unrestricted -- every Win32 failure raises.
        Call ``dispose()`` only after all children have exited.

        ``command_line`` (Atlas addition) supplies the raw CreateProcess command
        line instead of ``list2cmdline([command, *args])``.  It exists for
        ``cmd.exe /d /s /c <line>``, whose quoted redirects ``list2cmdline``
        would corrupt with backslash-escaped quotes; ``command`` then only names
        the executable in error messages.  Every other caller keeps argv
        semantics.
        """
        _require_windows()
        if not self._initialized or not self._token:
            raise RuntimeError("AclSandbox is not initialized: call init() first")
        if stdio not in ("pipe", "inherit"):
            raise ValueError(f"unknown AclSandbox stdio mode: {stdio!r}")
        if not isinstance(command, str) or not command:
            raise ValueError("AclSandbox.spawn requires a non-empty command")
        if command_line is not None and (
            not isinstance(command_line, str) or not command_line.strip()
        ):
            raise ValueError("AclSandbox.spawn command_line must be a non-empty string")
        if command_line is not None and args:
            raise ValueError("AclSandbox.spawn accepts args or command_line, not both")
        cwd_path = os.path.abspath(os.fspath(cwd)) if cwd is not None else os.getcwd()
        if not is_execution_world_path(cwd_path, windows=True):
            raise ValueError(
                f"AclSandbox.spawn cwd must be an absolute execution-world path: {cwd_path!r}"
            )
        if not os.path.isdir(cwd_path):
            raise ValueError(f"AclSandbox.spawn cwd is not a directory: {cwd_path!r}")
        if stdio == "inherit":
            if command_line is not None:
                raise ValueError("inherited stdio accepts args, not a raw command_line")
            spawned = spawn_sandboxed_inherited(
                win32_sync(),
                self._token,
                command=command,
                args=args,
                cwd=cwd_path,
                env=(self._child_env(env)),
            )
            return AclSandboxChild(
                pid=spawned.pid, process=spawned.process,
                stdout=None, stderr=None, job=spawned.job,
                timeout=timeout,
            )
        return spawn_sandboxed(
            win32_sync(),
            self._token,
            command=command,
            args=args,
            cwd=cwd_path,
            env=env,
            command_line=command_line,
            temp_dir=self._temp_dir_resolved,
        )

    def _child_env(self, env: Mapping[str, str] | None) -> dict[str, str]:
        """The child environment the sandbox promises (TMP/TEMP + caller)."""
        merged: dict[str, str] = dict(os.environ)
        if self._temp_dir_resolved:
            merged["TMP"] = self._temp_dir_resolved
            merged["TEMP"] = self._temp_dir_resolved
        if env:
            merged.update({str(key): str(value) for key, value in env.items()})
        return merged

    # -- dispose -----------------------------------------------------------

    def dispose(self) -> None:
        """Revoke the temp grants, free the SIDs, close the token, drop temp.

        Standing workspace ACEs stay (the reuse cache).  Idempotent: a second
        call does nothing.  Every step is attempted; failures raise
        :class:`AclCleanupError` after the state is cleared.
        """
        if not self._initialized:
            return
        self._initialized = False
        failures: list[BaseException] = []
        if self.manage_dacls:
            for path, sid in self._granted_paths:
                try:
                    revoke_write(path, sid)
                except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    failures.append(exc)
        for label, pointer in (
            ("workspace write SID", self._write_sid_ptr),
            ("temp write SID", self._temp_sid_ptr),
        ):
            free_sid_best_effort(pointer, label, failures)
        if self._token:
            try:
                _close(self._token, "restricted token")
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                failures.append(exc)
        for pointer in self._sid_allocations:
            free_sid_best_effort(pointer, "init SID allocation", failures)
        self._remove_owned_temp(failures)
        self._token = 0
        self._write_sid_ptr = self._temp_sid_ptr = 0
        self._sid_allocations = []
        self._granted_paths = []
        if failures:
            raise AclCleanupError(
                f"AclSandbox dispose completed with {len(failures)} cleanup failure(s)",
                failures,
            )

    def __enter__(self) -> AclSandbox:
        self.init()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.dispose()


def _create_pipe() -> tuple[int, int]:
    read_slot = _wt.HANDLE()
    write_slot = _wt.HANDLE()
    if not _kernel32.CreatePipe(
        ctypes.byref(read_slot), ctypes.byref(write_slot), None, 0
    ):
        raise _last_error_error("CreatePipe")
    read = _ptr(read_slot.value)
    write = _ptr(write_slot.value)
    if not read or not write:
        _close_best_effort(read)
        _close_best_effort(write)
        raise _win32_error("CreatePipe", ctypes.get_last_error(), "null pipe handle")
    return read, write


def require_directory(
    label: str,
    path: str,
    *,
    on_failure: Any | None = None,
) -> str:
    """Require *path* to be an existing directory, or fail loudly.

    The runner passes :func:`fail` as ``on_failure`` so a provider bug becomes
    the ``windows-acl-run:`` signature line the seam's runner-failure rules
    recognize; library callers get a ``ValueError``.
    """
    detail = f"{label} is not an existing directory: {path}"
    try:
        ok = isinstance(path, str) and os.path.isdir(path)
    except OSError:
        ok = False
    if ok:
        return path
    if on_failure is not None:
        on_failure(detail)
    raise ValueError(detail)


def _rmtree(directory: str) -> None:
    """Remove a directory we created; tolerate read-only files."""
    def _onerror(function: Any, path: str, exc_info: Any) -> None:
        try:
            os.chmod(path, stat.S_IWRITE)
            function(path)
        except OSError:
            raise

    # Python 3.11 spells the hook ``onerror``; ``onexc`` only exists from 3.12.
    shutil.rmtree(directory, onerror=_onerror)


def windows_acl_available() -> bool:
    """Whether this host can build a write-restricted token (probe).

    Opens the current process token and creates the two well-known SIDs the
    grants need; returns ``False`` with no exception on any failure.
    """
    if not IS_WINDOWS:
        return False
    token = 0
    try:
        token = open_current_process_token()
        low = make_well_known_sid(WinLowLabelSid)
        world = make_well_known_sid(WinWorldSid)
        _local_free(low, "probe Low label SID")
        _local_free(world, "probe world SID")
        return True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        # a probe answers yes/no
        return False
    finally:
        _close_best_effort(token)


# --- superseded-module compatibility ----------------------------------------
#
# ``atlas.windows_acl_sandbox`` (Wave 1) is superseded by this module.  Its
# per-call random capability SID and byte-for-byte DACL restore are replaced by
# the deterministic per-workspace SID, the revocable private-temp SID and the
# standing workspace grant; production no longer imports it (``atlas.sandbox``
# enters through ``atlas.windows_job_sandbox.run_in_job(acl_sandbox=True)``).
# The alias below keeps the old availability probe source-compatible for
# out-of-tree callers so the legacy file can be reduced to a re-export without
# a flag day.  Its read-only mode is NOT a drop-in for the old one: DSH's
# read-only grants no temp directory at all, while the old module granted a
# private scratch -- a deliberate boundary tightening, not an oversight.
acl_available = windows_acl_available


# --- bundled diagnosis skill (port of acl-skill.ts) -------------------------

ACL_DIAGNOSIS_SKILL = "diagnose-windows-sandbox-acl"

_SKILL_FRONTMATTER = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)")
_SKILL_DESCRIPTION = re.compile(r"^description\s*:\s*(.+)$", re.MULTILINE)

_ACL_SKILL_BODY = """\
# Diagnose Windows sandbox ACL failures

Use this skill when a confined Windows command failed and the structured
diagnosis says `acl_prep_failure`, `runner_spawn_failure`, or
`policy_denial` and the next action is not obvious.

1. Read the diagnosis payload: `category`, `blocked_path`, `can_escalate`,
   `suggested_fix`. A `policy_denial` with `can_escalate=true` is retry-able
   once with a wider `sandbox_permissions` plus a justification.
2. A `runner_spawn_failure` means the command never ran. Do not retry with
   wider permissions; check that the workspace and temp roots exist, are
   absolute, and that the temp root is outside the workspace.
3. An `acl_prep_failure` means host grants could not be applied. Check
   ownership and `WRITE_OWNER` on the workspace root
   (`icacls "<workspace>"`), and that the private temp parent is not inside
   the workspace.
4. A denial with `can_escalate=false` under `danger-full-access` is not a
   sandbox denial: inspect the command's own error.

Script: `scripts/diagnose-windows-sandbox-acl.ps1` prints the current ACL,
owner and integrity label of the workspace and temp roots.
"""

_ACL_SKILL_SCRIPT = """\
param([Parameter(Mandatory=$true)][string]$Workspace, [string]$TempRoot = $env:TEMP)
$ErrorActionPreference = 'Continue'
Write-Output "== workspace: $Workspace"
if (Test-Path -LiteralPath $Workspace) {
  (Get-Acl -LiteralPath $Workspace).Access | Format-Table IdentityReference,FileSystemRights,AccessControlType -AutoSize | Out-String
} else { Write-Output 'workspace does not exist' }
Write-Output "== temp root: $TempRoot"
if (Test-Path -LiteralPath $TempRoot) {
  (Get-Acl -LiteralPath $TempRoot).Access | Format-Table IdentityReference,FileSystemRights,AccessControlType -AutoSize | Out-String
} else { Write-Output 'temp root does not exist' }
"""


@dataclass(frozen=True)
class AclSkillDocument:
    """A parsed bundled skill: frontmatter description plus body content."""

    description: str
    content: str


def parse_skill(raw: object, path: str = "<inline>") -> AclSkillDocument:
    """Parse one bundled skill's YAML frontmatter and body.

    Only the `description` key is interpreted (that is all the skill registry
    needs before activation).  A missing frontmatter or description fails the
    registration instead of publishing a nameless skill.
    """
    if not isinstance(raw, str):
        raise ValueError(f"{ACL_DIAGNOSIS_SKILL}: {path} is not text")
    frontmatter = _SKILL_FRONTMATTER.match(raw)
    if frontmatter is None:
        raise ValueError(f"{ACL_DIAGNOSIS_SKILL}: {path} has no YAML frontmatter")
    described = _SKILL_DESCRIPTION.search(frontmatter.group(1))
    if described is None:
        raise ValueError(f"{ACL_DIAGNOSIS_SKILL}: {path} has no description")
    description = described.group(1).strip().strip("'\"")
    if not description:
        raise ValueError(f"{ACL_DIAGNOSIS_SKILL}: {path} has an empty description")
    return AclSkillDocument(
        description=description,
        content=raw[frontmatter.end():].strip(),
    )


@dataclass
class AclDiagnosisSkillRegistration:
    """A materialized private copy of the bundled diagnosis skill."""

    name: str
    description: str
    content: str
    locator: str
    resource_dir: str
    script: str

    def as_candidate(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "provider": "atlas-windows-acl",
            "source": "bundled",
            "locator": self.locator,
            "resource_base": {"kind": "directory", "path": self.resource_dir},
        }

    def dispose(self) -> None:
        """Remove the private resource directory (idempotent)."""
        _rmtree(self.resource_dir)


def register_acl_diagnosis_skill(directory: str | None = None) -> AclDiagnosisSkillRegistration:
    """Materialize the bundled diagnosis skill in a private resource directory.

    The skill is copied out of the module into a directory this registration
    owns, so an external PowerShell can execute the script even when the
    package lives inside a zip/asar-like archive.  Missing or invalid packaged
    assets fail registration; :meth:`AclDiagnosisSkillRegistration.dispose`
    removes the directory.
    """
    parent = directory
    if parent is not None:
        require_directory("ACL skill parent", os.path.abspath(os.fspath(parent)))
    resource_dir = tempfile.mkdtemp(prefix="atlas-acl-skill-", dir=parent)
    try:
        scripts = os.path.join(resource_dir, "scripts")
        os.makedirs(scripts)
        locator = os.path.join(resource_dir, "SKILL.md")
        payload = (
            "---\n"
            f"name: {ACL_DIAGNOSIS_SKILL}\n"
            "description: Diagnose Windows sandbox ACL, restricted-token and runner failures.\n"
            "---\n\n"
            + _ACL_SKILL_BODY
        )
        for path, content in (
            (locator, payload),
            (os.path.join(scripts, "diagnose-windows-sandbox-acl.ps1"), _ACL_SKILL_SCRIPT),
        ):
            if os.path.exists(path):
                raise FileExistsError(f"ACL skill asset already exists: {path}")
            with open(path, "x", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
        with open(locator, encoding="utf-8") as stream:
            document = parse_skill(stream.read(), locator)
        if not document.content:
            raise ValueError(f"{ACL_DIAGNOSIS_SKILL}: bundled skill body is empty")
        return AclDiagnosisSkillRegistration(
            name=ACL_DIAGNOSIS_SKILL,
            description=document.description,
            content=document.content,
            locator=locator,
            resource_dir=resource_dir,
            script=os.path.join(scripts, "diagnose-windows-sandbox-acl.ps1"),
        )
    except BaseException:
        _rmtree(resource_dir)
        raise


_ACL_SKILL_REGISTRATION: AclDiagnosisSkillRegistration | None = None


def ensure_acl_diagnosis_skill() -> AclDiagnosisSkillRegistration:
    """Return the process's materialized diagnosis skill, creating it once.

    Called by the host sandbox fallback before an ACL-confined command runs, so
    an agent that hits an ACL failure can read the bundled diagnosis instead of
    guessing.  A cleaner that removes the temp directory triggers a fresh
    registration rather than returning a dangling locator.
    """
    global _ACL_SKILL_REGISTRATION
    current = _ACL_SKILL_REGISTRATION
    if current is not None and os.path.isfile(current.locator):
        return current
    _ACL_SKILL_REGISTRATION = register_acl_diagnosis_skill()
    return _ACL_SKILL_REGISTRATION


# --- confinement runner (port of runner.ts) --------------------------------

RUNNER_SIGNATURE = "windows-acl-run"
RUNNER_FAILURE_EXIT = 127


class RunnerFailure(RuntimeError):
    """A runner-side failure diagnosed before (or instead of) the child."""


def fail(detail: str) -> None:
    """Print the runner-failure signature line and unwind."""
    sys.stderr.write(f"{RUNNER_SIGNATURE}: {detail}\n")
    sys.stderr.flush()
    raise RunnerFailure(detail)


@dataclass(frozen=True)
class RunnerArgs:
    """One parsed ``windows-acl-run`` invocation."""

    workspace: str
    temp: str
    mode: str
    write_sid: str | None
    temp_write_sid: str | None
    command: str
    args: tuple[str, ...]

    @property
    def seam_managed(self) -> bool:
        return self.write_sid is not None or self.temp_write_sid is not None


def parse_args(raw: Sequence[str]) -> RunnerArgs:
    """Parse the stable runner argv contract.

    ``[--workspace <dir> --temp <dir> --mode <mode> [--write-sid <sid>
    --temp-write-sid <sid>] -- <argv...>]``; every malformed token is a
    runner failure (exit 127), never a partially accepted command.
    """
    workspace: str | None = None
    temp: str | None = None
    mode: str | None = None
    write_sid: str | None = None
    temp_write_sid: str | None = None
    index = 0
    while index < len(raw):
        token = raw[index]
        if token == "--":
            index += 1
            break
        if not token.startswith("--"):
            fail(f"unknown argument: {token}")
        index += 1
        if index >= len(raw):
            fail(f"missing value after {token}")
        value = raw[index]
        index += 1
        if token == "--workspace":
            workspace = value
        elif token == "--temp":
            temp = value
        elif token == "--mode":
            mode = value
        elif token == "--write-sid":
            write_sid = value
        elif token == "--temp-write-sid":
            temp_write_sid = value
        else:
            fail(f"unknown argument: {token}")
    if workspace is None:
        fail("missing --workspace")
    if temp is None:
        fail("missing --temp")
    if mode not in ("read-only", "workspace-write"):
        fail(f"unknown mode: {mode}")
    command = raw[index] if index < len(raw) else None
    if not command:
        fail("missing command after --")
    return RunnerArgs(
        workspace=workspace,
        temp=temp,
        mode=mode,
        write_sid=write_sid,
        temp_write_sid=temp_write_sid,
        command=command,
        args=tuple(raw[index + 1:]),
    )


def build_runner_argv(
    workspace: str,
    temp_root: str,
    mode: str,
    command: Sequence[str],
    *,
    python_executable: str | None = None,
) -> list[str]:
    """The stable argv a caller spawns instead of its own (runner contract)."""
    if not command or not all(isinstance(item, str) and item for item in command):
        raise ValueError("runner command must be a non-empty argv of non-empty strings")
    if mode not in ("read-only", "workspace-write"):
        raise ValueError(f"unknown runner mode: {mode!r}")
    return [
        python_executable or sys.executable,
        "-m",
        __name__,
        "--workspace",
        workspace,
        "--temp",
        temp_root,
        "--mode",
        mode,
        "--",
        *command,
    ]


def main(argv: Sequence[str] | None = None) -> int:
    """The runner entry: confine one command and mirror its exit code.

    Every preparation failure prints ``windows-acl-run: <detail>`` and exits
    127; the child is never spawned unrestricted.  The workspace and temp
    directories are both validated in both modes, so a provider bug fails at
    the runner boundary rather than mid-child.
    """
    try:
        parsed = parse_args(list(sys.argv[1:] if argv is None else argv))
        require_directory("--workspace", parsed.workspace, on_failure=fail)
        require_directory("--temp", parsed.temp, on_failure=fail)
        if parsed.mode == "read-only" and parsed.seam_managed:
            fail("read-only does not accept --write-sid or --temp-write-sid")
        if parsed.mode == "workspace-write" and (
            (parsed.write_sid is None) != (parsed.temp_write_sid is None)
        ):
            fail("workspace-write requires --write-sid and --temp-write-sid together")
        if parsed.mode == "workspace-write":
            assert_temp_root_outside_workspace(parsed.workspace, parsed.temp)

        sandbox: AclSandbox | None = None
        initialized = False
        try:
            if parsed.mode == "workspace-write":
                canonical_workspace = os.path.realpath(parsed.workspace)
                write_sid = workspace_write_sid(canonical_workspace)
                # The Low label lives in the SACL and needs WRITE_OWNER; turn
                # the caller's owner right into the explicit ACE the grant
                # expects (only authority the caller already holds).
                ensure_caller_write_owner(parsed.workspace)
                if parsed.seam_managed:
                    if parsed.write_sid != write_sid:
                        fail("--write-sid does not match --workspace")
                    private_temp = os.path.realpath(parsed.temp)
                    expected_temp_sid = temp_write_sid(private_temp)
                    if parsed.temp_write_sid != expected_temp_sid:
                        fail("--temp-write-sid does not match --temp")
                    sandbox = AclSandbox(
                        writable_dirs=[parsed.workspace],
                        mode=parsed.mode,
                        temp_dir=private_temp,
                        write_sid=write_sid,
                        temp_write_sid=expected_temp_sid,
                        manage_dacls=False,
                    )
                else:
                    sandbox = AclSandbox(
                        writable_dirs=[parsed.workspace],
                        mode=parsed.mode,
                        temp_parent=parsed.temp,
                        write_sid=write_sid,
                    )
            else:
                sandbox = AclSandbox(writable_dirs=[], mode=parsed.mode)
            sandbox.init()
            initialized = True
            # The child runs where the RUNNER was launched, not at the
            # workspace root: the caller's working-directory choice (for
            # example a nested project subdirectory) is part of the command's
            # semantics, and the ACL boundary is expressed by the token, not
            # by this cwd.  DSH's runner inherits its own cwd the same way.
            child_cwd = os.getcwd()
            if not os.path.isdir(child_cwd):
                fail(f"runner cwd is not an existing directory: {child_cwd}")
            child = sandbox.spawn(
                parsed.command,
                list(parsed.args),
                cwd=child_cwd,
                stdio="inherit",
            )
            settled = child.wait()
            return int(settled.exit_code)
        finally:
            if initialized and sandbox is not None:
                try:
                    sandbox.dispose()
                except AclCleanupError as exc:
                    # Cleanup must not mask the child's exit code.
                    sys.stderr.write(f"{RUNNER_SIGNATURE}: cleanup: {exc}\n")
    except RunnerFailure:
        return RUNNER_FAILURE_EXIT
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError,
            ImportError, AssertionError) as error:
        # every failure is 127 + signature
        sys.stderr.write(
            f"{RUNNER_SIGNATURE}: {type(error).__name__}: {error}\n"
        )
        return RUNNER_FAILURE_EXIT


if __name__ == "__main__":  # pragma: no cover - process entry
    raise SystemExit(main())
