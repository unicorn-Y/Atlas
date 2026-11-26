"""Install-time decision layer for plugin packages.

``InstallScanner`` runs the static validator(s) over a staged package and turns
their findings into one of three actions:

``allow``
    nothing found;
``confirm``
    warnings only (the caller shows them and asks the user);
``block``
    at least one error, or a validator that crashed — fail closed.

The decision carries a tree digest (relative path + content hash, stable order)
so a later rescan, an update or an audit record can tell whether the bytes the
user approved are the bytes on disk. The digest implementation here is
independent of ``tools.skills_guard``; it never follows symlinks and skips the
same VCS/cache trees the static validator skips.

No cache is written by default: a cache inside the plugin directory would be
part of the package it describes, and the caller owns any out-of-band cache.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from atlas.plugins.static_validator import (
    ValidationFinding,
    ValidationResult,
    validate_plugin_package,
)

logger = logging.getLogger(__name__)

Action = Literal["allow", "confirm", "block"]

_DIGEST_SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
})

#: A validator is third-party code; any ordinary exception it raises becomes a
#: finding so the decision fails closed. ``BaseException`` (``KeyboardInterrupt``,
#: ``SystemExit``) still propagates. Naming the tuple documents the boundary.
_VALIDATOR_FAILURES: tuple[type[BaseException], ...] = (Exception,)


class _DigestBudgetError(Exception):
    """The tree is larger than the digest budget the scanner was given."""


@dataclass(frozen=True)
class ScanDecision:
    """The scanner's answer for one package."""

    action: Action
    findings: tuple[ValidationFinding, ...]
    digest: str
    package: str

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(sorted({finding.code for finding in self.findings}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "package": self.package,
            "digest": self.digest,
            "codes": list(self.codes),
            "findings": [finding.to_dict() for finding in self.findings],
        }


class InstallBlocked(RuntimeError):  # noqa: N818 -- public API name
    """A blocked :class:`ScanDecision` was asserted as installable."""

    def __init__(self, decision: ScanDecision) -> None:
        self.decision = decision
        self.codes = decision.codes
        self.package = decision.package
        codes = ", ".join(decision.codes) or "no codes"
        super().__init__(
            f"plugin install blocked by static checks ({codes}); package={decision.package!r}"
        )


class InstallScanner:
    """Run validators and a tree digest, then decide allow/confirm/block.

    Each validator is called as ``validator(root, manifest=..., max_files=...,
    max_file_bytes=...)``. Results are never cached: a cache inside the plugin
    directory would be part of the package it describes, and callers that want
    an out-of-band cache can key one on :attr:`ScanDecision.digest`.
    """

    def __init__(
        self,
        *,
        validators: Sequence[Callable[..., ValidationResult]] = (validate_plugin_package,),
        max_files: int = 5000,
        max_file_bytes: int = 2_000_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_files <= 0 or max_file_bytes <= 0:
            raise ValueError("scan budgets must be positive")
        self._validators = tuple(validators)
        self._max_files = int(max_files)
        self._max_file_bytes = int(max_file_bytes)
        #: Reserved for the caller's own cache TTL; this scanner never caches.
        self._clock = clock

    def scan_package(
        self, root: Path, *, manifest: dict[str, Any] | None = None,
    ) -> ScanDecision:
        """Validate ``root`` and return a decision; never raises for plugin content."""
        package = Path(root).expanduser()
        findings: list[ValidationFinding] = []
        for validator in self._validators:
            findings.extend(self._run_validator(validator, package, manifest))
        digest = self._digest_for(package, findings)
        return ScanDecision(
            action=_action_for(findings),
            findings=tuple(findings),
            digest=digest,
            package=package.name,
        )

    def _run_validator(
        self,
        validator: Callable[..., ValidationResult],
        package: Path,
        manifest: dict[str, Any] | None,
    ) -> list[ValidationFinding]:
        name = getattr(validator, "__name__", type(validator).__name__)
        try:
            result = validator(
                package,
                manifest=manifest,
                max_files=self._max_files,
                max_file_bytes=self._max_file_bytes,
            )
        except _VALIDATOR_FAILURES as exc:
            logger.warning(
                "plugin validator %s failed for %s: %s",
                name, package, type(exc).__name__, exc_info=True,
            )
            return [ValidationFinding(
                "error", "validator_failed",
                f"验证器 {name} 抛出 {type(exc).__name__}，按失败关闭处理",
                str(package),
            )]
        if not isinstance(result, ValidationResult):
            return [ValidationFinding(
                "error", "validator_failed",
                f"验证器 {name} 未返回 ValidationResult",
                str(package),
            )]
        if not result.ok and not any(item.severity == "error" for item in result.findings):
            return [
                *result.findings,
                ValidationFinding(
                    "error", "validator_failed",
                    f"验证器 {name} 报告失败但没有错误项",
                    str(package),
                ),
            ]
        return list(result.findings)

    def _digest_for(self, package: Path, findings: list[ValidationFinding]) -> str:
        try:
            return _tree_digest(package, max_files=self._max_files)
        except _DigestBudgetError:
            findings.append(ValidationFinding(
                "error", "scan_budget_exceeded",
                f"包内文件数超过摘要上限 {self._max_files}",
                str(package),
            ))
        except (OSError, ValueError) as exc:
            findings.append(ValidationFinding(
                "error", "scan_failed",
                f"无法生成包摘要: {type(exc).__name__}",
                str(package),
            ))
        return ""

    @staticmethod
    def assert_installable(decision: ScanDecision) -> None:
        """Raise :class:`InstallBlocked` for a ``block`` decision; otherwise return."""
        if decision.action == "block":
            raise InstallBlocked(decision)

    def rescan_after_install(self, root: Path) -> ScanDecision:
        """Scan the installed tree with the same validators (unified entry point)."""
        return self.scan_package(root)


def _action_for(findings: Sequence[ValidationFinding]) -> Action:
    if any(item.severity == "error" for item in findings):
        return "block"
    if findings:
        return "confirm"
    return "allow"


def _tree_digest(root: Path, *, max_files: int) -> str:
    """Stable sha256 over ``(relative path, content hash)`` rows, sorted by path."""
    rows: list[tuple[str, str]] = []
    for rel, path, is_link in _walk_for_digest(root):
        if len(rows) >= max_files:
            raise _DigestBudgetError(f"more than {max_files} files under {root}")
        if is_link:
            rows.append((rel, "link:" + os.readlink(path)))
        else:
            rows.append((rel, _file_sha256(path)))
    rows.sort()
    outer = hashlib.sha256()
    for rel, content in rows:
        outer.update(rel.encode("utf-8"))
        outer.update(b"\0")
        outer.update(content.encode("utf-8", errors="surrogatepass"))
        outer.update(b"\n")
    return outer.hexdigest()


def _walk_for_digest(root: Path) -> Iterator[tuple[str, Path, bool]]:
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        entries = sorted(os.scandir(directory), key=lambda item: item.name)
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            if entry.is_symlink():
                yield rel, Path(entry.path), True
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in _DIGEST_SKIP_DIRS:
                    continue
                stack.append((Path(entry.path), rel + "/"))
                continue
            if entry.is_file(follow_symlinks=False):
                yield rel, Path(entry.path), False


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(131_072), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


__all__ = [
    "Action",
    "InstallBlocked",
    "InstallScanner",
    "ScanDecision",
]
