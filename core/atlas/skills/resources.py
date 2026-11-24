"""Contained, read-only access to files bundled with an Agent Skill.

A skill directory is a small package: the instruction file plus optional
scripts, references, and templates.  Two properties must hold whenever a model
asks Atlas to load one of those bundled files:

* the request never reads outside the skill directory or one of its declared
  resource roots — lexically (``..``/absolute spellings), physically (symlinks),
  and on Windows through NTFS junctions;
* executable/script payloads are statically annotated before their contents are
  handed to the model, and that annotation is connected to the approval seam.

Containment uses :mod:`atlas.safety.fs_sandbox`'s canonical-path machinery
(``canonicalize_path`` / ``is_path_under``) rather than a second path fence.
The sandbox module resolves Windows reparse points component by component, so
a junction whose lexical spelling says "inside" is still denied when its target
leaves the skill root.  Reads are capped so a skill cannot hand the model an
unbounded file.
"""

from __future__ import annotations

import os
import re
import stat as stat_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from atlas.safety.fs_sandbox import (
    FsSandboxError,
    SandboxedFileSystem,
    is_path_under,
)

log = structlog.get_logger()

__all__ = [
    "BundledScriptRisk",
    "ResolvedSkillResource",
    "ResourceRead",
    "ScriptApprovalResult",
    "SkillResourceBinary",
    "SkillResourceDenied",
    "SkillResourceGuard",
    "authorize_bundled_script",
    "detect_bundled_file_risk",
    "guard_for_skill",
    "scan_bundled_scripts",
]

#: Extensions that can be executed directly or through an interpreter.  The
#: list is intentionally broad: a false positive only costs one approval prompt,
#: a false negative would hand executable payload to the model silently.
RISKY_EXTENSIONS = frozenset({
    ".bat", ".cmd", ".com", ".cpl", ".dll", ".exe", ".gadget", ".hta", ".jar",
    ".js", ".jse", ".lnk", ".mjs", ".msi", ".msp", ".php", ".pl", ".ps1",
    ".psm1", ".py", ".pyc", ".pyw", ".rb", ".reg", ".scr", ".sh", ".so",
    ".dylib", ".vbe", ".vbs", ".wsf", ".wsh", ".bash", ".zsh", ".fish",
    ".ts", ".tsx", ".cjs", ".coffee", ".lua",
})

_SHEBANG_RE = re.compile(rb"\A#!\s*(\S{1,120})")
_HEADER_BYTES = 160
_MAX_SCAN_FILES = 500
_MAX_RESOURCE_BYTES = 512 * 1024
_MAX_WALK_DEPTH = 12

_CANONICAL_FS = SandboxedFileSystem()


class SkillResourceDenied(PermissionError):  # noqa: N818 - public code name, mirrors DSH
    """The requested bundled resource is not containable to the skill root."""

    code = "SKILL_RESOURCE_DENIED"

    def __init__(
        self,
        message: str,
        *,
        skill: str,
        path: str,
        reason: str = "outside_skill_root",
        blocked_path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.skill = skill
        self.path = path
        self.reason = reason
        self.blocked_path = blocked_path or path

    def as_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "skill": self.skill,
            "path": self.path,
            "reason": self.reason,
            "blocked_path": self.blocked_path,
            "message": str(self),
        }


class SkillResourceBinary(ValueError):  # noqa: N818 - structured payload, not a bare error
    """A bundled resource exists but is not valid UTF-8 text."""

    code = "SKILL_RESOURCE_BINARY"

    def __init__(self, message: str, *, path: str, size: int) -> None:
        super().__init__(message)
        self.path = path
        self.size = size


@dataclass(frozen=True)
class ResolvedSkillResource:
    """One resource path after lexical and physical containment checks."""

    relative_path: str
    path: str
    display_path: str
    size: int
    exists: bool
    is_file: bool


@dataclass(frozen=True)
class ResourceRead:
    """Bounded text read of a contained resource."""

    relative_path: str
    path: str
    text: str
    size: int
    truncated: bool


@dataclass(frozen=True)
class BundledScriptRisk:
    """Static annotation for one executable/script payload in a skill bundle."""

    skill: str
    relative_path: str
    absolute_path: str
    reasons: tuple[str, ...]
    size: int = 0
    requires_approval: bool = True
    risk: str = "high"

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "relative_path": self.relative_path,
            "absolute_path": self.absolute_path,
            "reasons": list(self.reasons),
            "size": self.size,
            "requires_approval": self.requires_approval,
            "risk": self.risk,
        }


@dataclass(frozen=True)
class ScriptApprovalResult:
    """Outcome of asking the approval seam about a bundled script read."""

    requires_approval: bool
    approved: bool
    outcome: str | None
    risk: str
    reasons: tuple[str, ...]
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "requires_approval": self.requires_approval,
            "approved": self.approved,
            "outcome": self.outcome,
            "risk": self.risk,
            "reasons": list(self.reasons),
            "detail": self.detail,
        }


def _canonical(path: Path | str, *, skill: str = "") -> str:
    """Physical canonical spelling via the shared sandbox path machinery."""
    try:
        return _CANONICAL_FS.canonical_target(path).target_key
    except (FsSandboxError, OSError, ValueError) as exc:
        raise SkillResourceDenied(
            f"resource path cannot be canonicalized: {path!r}",
            skill=skill, path=str(path), reason="canonicalization_failed",
            blocked_path=str(path),
        ) from exc


def _segments(relative: str) -> list[str]:
    return [part for part in re.split(r"[\\/]+", relative) if part not in ("", ".")]


def _validate_relative(relative: str, *, label: str = "resource path") -> str:
    """Reject absolute, drive-qualified, ``..``-bearing, and NUL-bearing spellings."""
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise ValueError(f"{label} must be a non-empty relative path without NUL bytes")
    text = relative.replace("\\", "/")
    if text.startswith("/") or text.startswith("//"):
        raise ValueError(f"{label} must be relative: {relative!r}")
    if Path(relative).is_absolute():
        raise ValueError(f"{label} must be relative: {relative!r}")
    # ``C:foo`` is drive-relative on Windows: is_absolute() is false, but it
    # still resolves against the drive's current directory.
    drive, _tail = os.path.splitdrive(relative)
    if drive:
        raise ValueError(f"{label} must not carry a drive prefix: {relative!r}")
    if any(part == ".." for part in _segments(relative)):
        raise ValueError(f"{label} must not contain '..': {relative!r}")
    return "/".join(_segments(relative))


class SkillResourceGuard:
    """Containment fence for one skill directory and its declared resource roots."""

    def __init__(
        self,
        skill_name: str,
        skill_dir: str | Path,
        declared_roots: Sequence[str] = (),
    ) -> None:
        self.skill_name = skill_name
        self.display_root = str(skill_dir)
        try:
            root_key = _canonical(Path(skill_dir), skill=skill_name)
        except SkillResourceDenied:
            raise
        if not os.path.isdir(root_key):
            raise SkillResourceDenied(
                f"skill directory is missing: {skill_dir!r}",
                skill=skill_name, path=str(skill_dir), reason="skill_root_missing",
                blocked_path=root_key,
            )
        self.root_path = root_key
        allowed: list[str] = [root_key]
        for raw in declared_roots:
            try:
                relative = _validate_relative(raw, label="declared resource root")
            except ValueError as exc:
                raise SkillResourceDenied(
                    str(exc), skill=skill_name, path=str(raw),
                    reason="invalid_declared_root",
                ) from exc
            candidate = Path(root_key) / relative
            try:
                key = _canonical(candidate, skill=skill_name)
            except SkillResourceDenied:
                raise
            if not is_path_under(key, root_key, case_sensitive=None, physical=True):
                raise SkillResourceDenied(
                    f"declared resource root escapes the skill directory: {raw!r}",
                    skill=skill_name, path=str(raw), reason="declared_root_escapes",
                    blocked_path=key,
                )
            if key not in allowed:
                allowed.append(key)
        self.allowed_roots: tuple[str, ...] = tuple(allowed)

    def _is_allowed(self, canonical: str) -> bool:
        return any(
            is_path_under(canonical, root, case_sensitive=None, physical=True)
            for root in self.allowed_roots
        )

    def resolve(self, relative: str) -> ResolvedSkillResource:
        """Resolve a resource spelling to a contained canonical file path.

        Lexical escapes are rejected before any filesystem access; physical
        escapes (symlink/junction targets) are rejected after canonicalization.
        Missing files resolve with ``exists=False`` — the caller decides
        whether absence is an error.
        """
        try:
            normalized = _validate_relative(relative)
        except ValueError as exc:
            raise SkillResourceDenied(
                str(exc), skill=self.skill_name, path=str(relative),
                reason="invalid_path",
            ) from exc
        display = Path(self.root_path) / Path(normalized)
        canonical = _canonical(display, skill=self.skill_name)
        if not self._is_allowed(canonical):
            log.warning(
                "skills.resource_escape_denied", skill=self.skill_name,
                path=normalized, blocked_path=canonical,
            )
            raise SkillResourceDenied(
                f"resource {normalized!r} resolves outside the skill directory",
                skill=self.skill_name, path=normalized, reason="outside_skill_root",
                blocked_path=canonical,
            )
        try:
            info = os.stat(canonical)
            exists = True
            size = int(info.st_size)
            is_file = stat_module.S_ISREG(info.st_mode)
        except OSError:
            exists = False
            size = 0
            is_file = False
        return ResolvedSkillResource(
            relative_path=normalized,
            path=canonical,
            display_path=str(display),
            size=size,
            exists=exists,
            is_file=is_file,
        )

    def read_text(
        self,
        relative: str,
        *,
        max_bytes: int = _MAX_RESOURCE_BYTES,
        encoding: str = "utf-8",
    ) -> ResourceRead:
        """Read one contained resource as text, bounded by *max_bytes*.

        An oversized file is truncated at a character boundary and reported;
        the caller never receives more than the cap.
        """
        if not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        resolved = self.resolve(relative)
        if not resolved.exists:
            raise FileNotFoundError(f"resource does not exist: {resolved.relative_path}")
        if not resolved.is_file:
            raise IsADirectoryError(f"resource is not a file: {resolved.relative_path}")
        with open(resolved.path, "rb") as handle:
            payload = handle.read(max_bytes + 1)
        truncated = len(payload) > max_bytes
        if truncated:
            payload = payload[:max_bytes]
        # Drop a trailing partial multi-byte sequence instead of decoding a
        # replacement character: a truncated resource still reads as clean text.
        while payload:
            try:
                text = payload.decode(encoding)
                break
            except UnicodeDecodeError as exc:
                if not truncated or exc.end != len(payload):
                    raise SkillResourceBinary(
                        f"resource is not valid {encoding} text: {resolved.relative_path}",
                        path=resolved.path, size=resolved.size,
                    ) from exc
                payload = payload[:-1]
        else:
            text = ""
        return ResourceRead(
            relative_path=resolved.relative_path,
            path=resolved.path,
            text=text,
            size=resolved.size,
            truncated=truncated,
        )

    def walk_files(self, *, max_files: int = _MAX_SCAN_FILES) -> list[str]:
        """Relative file paths under the skill root, without following links.

        The walk never descends into a symlinked/junction directory and never
        emits a file whose canonical path leaves the allowed roots.
        """
        if not isinstance(max_files, int) or max_files < 1:
            raise ValueError("max_files must be a positive integer")
        results: list[str] = []
        root = self.root_path
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            depth = len(Path(current).relative_to(root).parts)
            if depth >= _MAX_WALK_DEPTH:
                dirnames[:] = []
            # Never descend through a link or a junction whose canonical target
            # leaves the allowed roots.  os.walk's followlinks flag skips POSIX
            # symlinks but not every Windows reparse-point dialect, so the
            # guard's canonical containment is the authoritative prune.
            kept_dirs: list[str] = []
            for name in sorted(dirnames):
                full = os.path.join(current, name)
                if os.path.islink(full):
                    continue
                try:
                    relative = Path(full).relative_to(root).as_posix()
                    if self.resolve(relative).exists:
                        kept_dirs.append(name)
                except (SkillResourceDenied, ValueError, OSError):
                    continue
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                full = os.path.join(current, name)
                try:
                    relative = Path(full).relative_to(root).as_posix()
                    resolved = self.resolve(relative)
                except (SkillResourceDenied, ValueError, OSError):
                    continue
                if resolved.exists and resolved.is_file:
                    results.append(resolved.relative_path)
                if len(results) >= max_files:
                    return results
        return results


def guard_for_skill(skill: Any) -> SkillResourceGuard:
    """Build the containment fence for a :class:`~atlas.skills.SkillInfo`."""
    path = Path(str(getattr(skill, "path", "")))
    return SkillResourceGuard(
        str(getattr(skill, "name", "")),
        path.parent,
        tuple(getattr(skill, "resources", ()) or ()),
    )


def detect_bundled_file_risk(
    guard: SkillResourceGuard,
    relative: str,
    *,
    resolved: ResolvedSkillResource | None = None,
) -> BundledScriptRisk | None:
    """Statically classify one bundled file as executable/script payload.

    The detection is extension-based plus a shebang sniff for extension-less
    files; on POSIX hosts an executable mode bit also qualifies.  No file is
    executed and nothing outside the skill root is read.
    """
    resolved = resolved or guard.resolve(relative)
    if not resolved.exists or not resolved.is_file:
        return None
    reasons: list[str] = []
    suffix = Path(resolved.path).suffix.casefold()
    if suffix in RISKY_EXTENSIONS:
        reasons.append(f"extension:{suffix}")
    if os.name != "nt":
        try:
            if os.stat(resolved.path).st_mode & 0o111:
                reasons.append("executable-bit")
        except OSError:
            pass
    try:
        with open(resolved.path, "rb") as handle:
            header = handle.read(_HEADER_BYTES)
    except OSError:
        header = b""
    match = _SHEBANG_RE.match(header)
    if match:
        interpreter = match.group(1).decode("utf-8", "replace")
        reasons.append(f"shebang:#!{interpreter}")
    if not reasons:
        return None
    # Deduplicate while preserving a deterministic order.
    unique = tuple(dict.fromkeys(reasons))
    return BundledScriptRisk(
        skill=guard.skill_name,
        relative_path=resolved.relative_path,
        absolute_path=resolved.path,
        reasons=unique,
        size=resolved.size,
        requires_approval=True,
        risk="high",
    )


def scan_bundled_scripts(
    guard: SkillResourceGuard,
    *,
    max_files: int = _MAX_SCAN_FILES,
) -> list[BundledScriptRisk]:
    """Return static risk annotations for every script payload in the bundle."""
    risks: list[BundledScriptRisk] = []
    for relative in guard.walk_files(max_files=max_files):
        try:
            risk = detect_bundled_file_risk(guard, relative)
        except (SkillResourceDenied, FileNotFoundError, OSError):
            continue
        if risk is not None and risk.relative_path != "SKILL.md":
            risks.append(risk)
    risks.sort(key=lambda item: item.relative_path)
    return risks


async def authorize_bundled_script(
    risk: BundledScriptRisk | Mapping[str, Any] | None,
    *,
    approval_service: Any | None = None,
    session_id: str = "skills",
    tool_name: str = "skill_resource",
    call_id: str | None = None,
    timeout: float | None = None,
    reason: str | None = None,
    path_prefix: str | None = None,
) -> ScriptApprovalResult:
    """Connect a static script annotation to the approval seam.

    With an injected :class:`~atlas.safety.approval_service.ApprovalService`,
    the read asks for one high-risk approval scoped to the skill directory and
    returns the settled outcome.  Without a service the call fails closed and
    returns ``requires_approval=True`` plus the structured annotation, so a
    caller can surface the decision surface instead of reading the payload.
    """
    if risk is None:
        return ScriptApprovalResult(
            requires_approval=False, approved=True, outcome=None,
            risk="low", reasons=(),
        )
    if isinstance(risk, Mapping):
        relative_path = str(risk.get("relative_path", ""))
        reasons = tuple(str(item) for item in risk.get("reasons", ()))
        risk_level = str(risk.get("risk", "high"))
        requires = bool(risk.get("requires_approval", True))
        skill = str(risk.get("skill", ""))
        absolute_path = str(risk.get("absolute_path", ""))
    else:
        relative_path = risk.relative_path
        reasons = risk.reasons
        risk_level = risk.risk
        requires = risk.requires_approval
        skill = risk.skill
        absolute_path = risk.absolute_path
    if not requires:
        return ScriptApprovalResult(
            requires_approval=False, approved=True, outcome=None,
            risk=risk_level, reasons=reasons,
        )
    if approval_service is None:
        return ScriptApprovalResult(
            requires_approval=True, approved=False, outcome=None,
            risk=risk_level, reasons=reasons,
            detail=(
                "approval service is not wired; reading a bundled executable/script "
                "requires an explicit approval decision"
            ),
        )
    ask_reason = reason or (
        f"Read bundled script {relative_path!r} from skill {skill!r}; "
        f"detected: {', '.join(reasons) or 'script payload'}"
    )
    try:
        outcome = await approval_service.request(
            tool_name=tool_name,
            session_id=session_id,
            call_id=call_id,
            reason=ask_reason,
            timeout=timeout,
            operation="read",
            risk=risk_level,
            path_prefix=path_prefix or (str(Path(absolute_path).parent) if absolute_path else None),
            arguments={
                "skill": skill,
                "path": relative_path,
                "reasons": list(reasons),
            },
        )
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError,
            AttributeError, AssertionError) as exc:
        # approval failure must fail closed
        log.warning(
            "skills.script_approval_failed", skill=skill, path=relative_path,
            error=str(exc),
        )
        return ScriptApprovalResult(
            requires_approval=True, approved=False, outcome=None,
            risk=risk_level, reasons=reasons,
            detail=f"approval request failed: {type(exc).__name__}: {exc}",
        )
    value = str(getattr(outcome, "value", outcome))
    approved = value == "allowed-once"
    return ScriptApprovalResult(
        requires_approval=not approved,
        approved=approved,
        outcome=value,
        risk=risk_level,
        reasons=reasons,
        detail="" if approved else "approval was not granted",
    )
