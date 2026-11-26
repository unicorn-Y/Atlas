"""Quarantine, audit, lint, publish, lock and provenance for hub installs.

Every downloaded bundle is validated path-by-path, written into
``<skills_root>/.quarantine/<uuid>/<name>``, audited and linted there, and only
then atomically published with :func:`os.replace`.  Refusals never leave a
partial tree in the skills root: the quarantine staging directory is removed
before the exception propagates.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from atlas.skills.hub.models import (
    HubBundle,
    HubError,
    HubInstallRefused,
    HubNotFound,
    HubSkill,
    HubSourceError,
    bundle_digest,
    content_bytes,
    validate_rel_path,
)
from atlas.skills.hub.search import HubSearchEngine, canonical_skill_name
from atlas.skills.hub.sources import (
    DirectorySource,
    GitHubSource,
    HubSource,
    LocalIndexSource,
)
from atlas.skills.linter import LintResult, lint_skill
from atlas.skills.lockfile import LockEntry, SkillLockfile, tree_digest
from atlas.skills.provenance import PROVENANCE_SOURCES, SkillProvenanceLedger
from atlas.skills.security_audit import AuditResult, audit_skill_tree

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_FORBIDDEN_SEGMENTS = frozenset({
    ".git", ".quarantine", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
})


def _safe_skill_name(name: str) -> str:
    if not isinstance(name, str):
        raise HubInstallRefused("skill name must be a string")
    candidate = name.strip().casefold().replace("_", "-")
    if _NAME_RE.fullmatch(candidate) is None:
        raise HubInstallRefused(
            "skill name must match ^[a-z0-9][a-z0-9-]{0,63}$ after canonicalization"
        )
    return candidate


def _audit_finding_summary(finding: Any) -> dict[str, Any]:
    if isinstance(finding, dict):
        source = finding
    elif hasattr(finding, "to_dict"):
        source = finding.to_dict()
    else:
        source = {
            "path": getattr(finding, "path", ""),
            "line": getattr(finding, "line", 0),
            "rule": getattr(finding, "rule", "unknown"),
            "severity": getattr(finding, "severity", "unknown"),
        }
    return {
        "path": str(source.get("path", "")),
        "line": source.get("line", 0),
        "rule": str(source.get("rule", "unknown")),
        "severity": str(source.get("severity", "unknown")),
    }


def _lint_finding_summary(finding: Any) -> dict[str, Any]:
    if isinstance(finding, dict):
        source = finding
    elif hasattr(finding, "to_dict"):
        source = finding.to_dict()
    else:
        source = {
            "rule": getattr(finding, "rule", "unknown"),
            "severity": getattr(finding, "severity", "unknown"),
            "line": getattr(finding, "line", None),
        }
    return {
        "rule": str(source.get("rule", "unknown")),
        "severity": str(source.get("severity", "unknown")),
        "line": source.get("line"),
    }


def _tree_has_symlink(root: Path) -> bool:
    if not root.is_dir():
        return True
    try:
        for directory, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(directory)
            for dirname in dirnames:
                if (current / dirname).is_symlink():
                    return True
            for filename in filenames:
                if (current / filename).is_symlink():
                    return True
    except OSError:
        return True
    return False


class HubInstaller:
    """End-to-end install engine.  No catalog or skill content is built in."""

    def __init__(
        self,
        *,
        engine: HubSearchEngine,
        skills_root: Path,
        audit: Callable[[Path], AuditResult] = audit_skill_tree,
        lint: Callable[[Path], LintResult] = lint_skill,
        lock: SkillLockfile | None = None,
        ledger: SkillProvenanceLedger | None = None,
        max_files: int = 2000,
        max_bytes: int = 20_000_000,
    ) -> None:
        self.engine = engine
        self.skills_root = Path(skills_root)
        self.audit = audit
        self.lint = lint
        self.lock = lock if lock is not None else SkillLockfile(self.skills_root)
        self.ledger = ledger if ledger is not None else SkillProvenanceLedger(self.skills_root)
        self.max_files = max(1, int(max_files))
        self.max_bytes = max(1, int(max_bytes))
        self.max_file_bytes = min(2_000_000, self.max_bytes)
        self.quarantine_root = self.skills_root / ".quarantine"

    # -- lookup ----------------------------------------------------------
    def _source_for(self, source_name: str) -> HubSource:
        for candidate in self.engine.sources:
            if candidate.name.casefold() == source_name.casefold():
                return candidate
        raise HubError(f"unknown skill source: {source_name}", code="unknown_source")

    async def resolve(self, name_or_id: str, *, source: str | None = None) -> HubSkill:
        """Resolve an exact name or id; ambiguity requires an explicit source."""
        query = name_or_id.strip() if isinstance(name_or_id, str) else ""
        if not query:
            raise HubError("skill name or id must not be empty", code="invalid_query")
        result = await self.engine.search(query, limit=50, source=source)
        canonical = canonical_skill_name(query)
        lowered = query.casefold()
        matches = [
            item for item in result.items
            if item.id == query
            or item.id.casefold() == lowered
            or item.name.casefold() == lowered
            or canonical_skill_name(item.name) == canonical
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise HubError(
                f"skill query is ambiguous: {query}; specify a source",
                code="ambiguous_skill",
                details={
                    "candidates": [
                        {"id": item.id, "name": item.name, "source": item.source}
                        for item in matches[:20]
                    ],
                    "source_errors": [dict(error) for error in result.errors],
                },
            )
        raise HubNotFound(
            f"skill not found: {query}",
            details={
                "candidates": [
                    {"id": item.id, "name": item.name, "source": item.source}
                    for item in result.items[:10]
                ],
                "source_errors": [dict(error) for error in result.errors],
            },
        )

    # -- bundle safety ---------------------------------------------------
    def _validate_bundle(self, files: Any) -> dict[str, str]:
        if not isinstance(files, dict) or not files:
            raise HubInstallRefused("skill bundle must contain a files object")
        if len(files) > self.max_files:
            raise HubInstallRefused(
                f"skill bundle exceeds the file count limit ({self.max_files})"
            )
        normalized: dict[str, str] = {}
        folded: set[str] = set()
        total = 0
        for relative, content in files.items():
            try:
                validate_rel_path(relative)
            except ValueError as exc:
                raise HubInstallRefused(str(exc)) from exc
            segments = {segment.casefold() for segment in relative.split("/")}
            if segments & _FORBIDDEN_SEGMENTS:
                raise HubInstallRefused(f"forbidden bundle path segment: {relative}")
            if relative.casefold() == "skill.md" and relative != "SKILL.md":
                raise HubInstallRefused("the root manifest must be named exactly 'SKILL.md'")
            if relative.casefold() != "skill.md" and relative.casefold().endswith("/skill.md"):
                raise HubInstallRefused(f"nested SKILL.md is not allowed: {relative}")
            if not isinstance(content, str):
                raise HubInstallRefused(f"bundle file content must be text: {relative}")
            try:
                data = content_bytes(content)
            except ValueError as exc:
                raise HubInstallRefused(str(exc)) from exc
            if len(data) > self.max_file_bytes:
                raise HubInstallRefused(f"bundle file exceeds size limit: {relative}")
            total += len(data)
            if total > self.max_bytes:
                raise HubInstallRefused("skill bundle exceeds the total size limit")
            key = relative.casefold()
            if key in folded:
                raise HubInstallRefused("skill bundle contains case-colliding paths")
            folded.add(key)
            normalized[relative] = content
        if "SKILL.md" not in normalized:
            raise HubInstallRefused("skill bundle is missing SKILL.md at its root")
        return {relative: normalized[relative] for relative in sorted(normalized)}

    def _new_staging(self, skill_name: str) -> tuple[Path, Path]:
        try:
            self.skills_root.mkdir(parents=True, exist_ok=True)
            if self.quarantine_root.is_symlink():
                raise HubInstallRefused("quarantine directory is a symlink")
            self.quarantine_root.mkdir(exist_ok=True)
            staging = self.quarantine_root / uuid.uuid4().hex
            staging.mkdir()
        except OSError as exc:
            raise HubInstallRefused("cannot create the quarantine staging directory") from exc
        return staging, staging / skill_name

    def _cleanup(self, staging: Path) -> None:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            self.quarantine_root.rmdir()
        except OSError:
            return

    def _write_staging(self, destination: Path, files: dict[str, str]) -> None:
        destination.mkdir(parents=True, exist_ok=False)
        for relative, content in files.items():
            target = destination.joinpath(*relative.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as handle:
                handle.write(content_bytes(content))

    # -- gates -----------------------------------------------------------
    def _run_audit(
        self, skill_dir: Path, *, allow_caution: bool
    ) -> tuple[str, list[dict[str, Any]]]:
        try:
            result = self.audit(skill_dir)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
            raise HubInstallRefused(
                "security audit could not complete; refusing installation",
                details={"error": str(exc)},
            ) from exc
        verdict_object = getattr(result, "verdict", None)
        if verdict_object is None:
            raise HubInstallRefused("security audit returned no verdict")
        verdict = str(getattr(verdict_object, "value", verdict_object)).casefold()
        blocked = bool(getattr(result, "blocked", verdict == "dangerous"))
        findings = getattr(result, "findings", ()) or ()
        summaries = [_audit_finding_summary(finding) for finding in findings][:200]
        if blocked or verdict == "dangerous":
            rules = sorted({summary["rule"] for summary in summaries})
            raise HubInstallRefused(
                "security audit verdict is DANGEROUS; installation blocked",
                verdict="dangerous",
                findings=summaries,
                details={"rules": rules, "finding_count": len(summaries)},
            )
        if verdict == "caution" and not allow_caution:
            rules = sorted({summary["rule"] for summary in summaries})
            raise HubInstallRefused(
                "security audit verdict is CAUTION; pass allow_caution=true to install",
                verdict="caution",
                findings=summaries,
                details={"rules": rules, "finding_count": len(summaries)},
            )
        if verdict not in {"clean", "caution", "dangerous"}:
            raise HubInstallRefused(f"unknown security audit verdict: {verdict}")
        return verdict, summaries

    def _run_lint(self, skill_dir: Path, target_name: str) -> str:
        try:
            result = self.lint(skill_dir / "SKILL.md")
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
            raise HubInstallRefused(
                "skill lint could not complete; refusing installation",
                details={"error": str(exc)},
            ) from exc
        errors = getattr(result, "errors", None)
        if errors is None:
            findings = getattr(result, "findings", ()) or ()
            errors = [
                finding for finding in findings
                if getattr(finding, "severity", "") == "error"
            ]
        if getattr(result, "ok", True) is False or errors:
            summaries = [_lint_finding_summary(finding) for finding in errors][:100]
            raise HubInstallRefused(
                "skill lint reported errors; installation refused",
                findings=summaries,
                details={
                    "rules": sorted({summary["rule"] for summary in summaries}),
                    "error_count": len(summaries),
                },
            )
        frontmatter = getattr(result, "frontmatter", {}) or {}
        name = frontmatter.get("name")
        if not isinstance(name, str) or name != target_name:
            raise HubInstallRefused(
                "SKILL.md frontmatter name must equal the installed directory name"
            )
        version = frontmatter.get("version")
        return version if isinstance(version, str) else ""

    async def _stage(
        self,
        files: dict[str, str],
        target_name: str,
        *,
        allow_caution: bool,
    ) -> tuple[Path, Path, str, str]:
        staging, skill_dir = self._new_staging(target_name)
        try:
            self._write_staging(skill_dir, files)
            verdict, _ = self._run_audit(skill_dir, allow_caution=allow_caution)
            version = self._run_lint(skill_dir, target_name)
        except HubInstallRefused:
            self._cleanup(staging)
            raise
        except (OSError, ValueError) as exc:
            self._cleanup(staging)
            raise HubInstallRefused(
                "could not stage the skill bundle", details={"error": str(exc)}
            ) from exc
        return staging, skill_dir, version, verdict

    async def _revision(self, source: HubSource, skill_id: str, fallback: str) -> str:
        try:
            revision = await source.revisions(skill_id)
        except (HubError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            return fallback
        return revision or fallback

    async def _fetch_bundle(self, source: HubSource, skill: HubSkill) -> HubBundle:
        try:
            bundle = await source.fetch(skill.id)
        except HubSourceError as exc:
            raise HubInstallRefused(
                "source could not deliver a safe skill bundle",
                details={"error": str(exc)},
            ) from exc
        if not isinstance(bundle, HubBundle):
            raise HubSourceError(f"{source.name} returned an invalid bundle")
        if bundle.skill.id != skill.id:
            raise HubSourceError("source returned a bundle for a different skill id")
        return bundle

    def _provenance_source(self, skill: HubSkill, source: HubSource) -> str:
        if isinstance(source, GitHubSource):
            return "github"
        if isinstance(source, (DirectorySource, LocalIndexSource)):
            return "local"
        lowered = skill.source.casefold()
        if lowered in PROVENANCE_SOURCES:
            return lowered
        if "github" in lowered:
            return "github"
        if "local" in lowered or "directory" in lowered:
            return "local"
        return "hub"

    def _provenance_source_name(self, source_name: str) -> str:
        lowered = source_name.casefold()
        if lowered in PROVENANCE_SOURCES:
            return lowered
        if "github" in lowered:
            return "github"
        if "local" in lowered or "directory" in lowered:
            return "local"
        return "hub"

    def _rollback_install(self, target_name: str, target: Path) -> None:
        self._cleanup(target)
        try:
            self.lock.remove(target_name)
        except (OSError, ValueError, RuntimeError):
            return

    # -- public operations ----------------------------------------------
    async def install(
        self,
        skill_id_or_name: str,
        *,
        source: str | None = None,
        allow_caution: bool = False,
        actor: str = "user",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Fetch, validate, audit, lint and publish one skill."""
        skill = await self.resolve(skill_id_or_name, source=source)
        selected_source = self._source_for(skill.source)
        bundle = await self._fetch_bundle(selected_source, skill)
        files = self._validate_bundle(bundle.files)
        payload_digest = bundle_digest(files)
        target_name = _safe_skill_name(bundle.skill.name or skill.name)
        target = self.skills_root / target_name
        if target.exists():
            if target.is_symlink() or not target.is_dir() or _tree_has_symlink(target):
                raise HubInstallRefused(
                    "install target exists and is not a regular directory"
                )
            try:
                existing_digest = tree_digest(target)
            except (OSError, ValueError) as exc:
                raise HubInstallRefused(
                    "existing install target could not be hashed"
                ) from exc
            if existing_digest == payload_digest:
                return {
                    "status": "unchanged",
                    "name": target_name,
                    "digest": payload_digest,
                    "source": skill.source,
                }
            raise HubInstallRefused("already installed; use update")
        revision = await self._revision(selected_source, skill.id, payload_digest)
        staging, skill_dir, version, verdict = await self._stage(
            files, target_name, allow_caution=allow_caution,
        )
        if dry_run:
            self._cleanup(staging)
            return {
                "status": "dry_run",
                "name": target_name,
                "version": version,
                "digest": payload_digest,
                "source": skill.source,
                "verdict": verdict,
            }
        try:
            os.replace(skill_dir, target)
        except OSError as exc:
            self._cleanup(staging)
            raise HubInstallRefused("could not publish the staged skill") from exc
        self._cleanup(staging)
        try:
            lock_entry = self.lock.record(
                target,
                name=target_name,
                version=version or bundle.skill.version or "0.0.0",
                source=skill.source,
                revision=revision,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self._rollback_install(target_name, target)
            raise HubError(
                "skill installed but the lockfile could not be written; rolled back",
                code="lockfile_failed",
                details={"error": str(exc)},
            ) from exc
        try:
            self.ledger.append(
                target_name,
                "install",
                source=self._provenance_source(skill, selected_source),
                source_url=skill.download_url or skill.id,
                revision=revision,
                digest=payload_digest,
                actor=actor,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self._rollback_install(target_name, target)
            raise HubError(
                "skill installed but provenance could not be recorded; rolled back",
                code="provenance_failed",
                details={"error": str(exc)},
            ) from exc
        return {
            "status": "installed",
            "name": target_name,
            "version": lock_entry.version,
            "digest": payload_digest,
            "source": skill.source,
            "revision": revision,
            "path": str(target),
        }

    async def update(
        self,
        name: str,
        *,
        source: str | None = None,
        allow_caution: bool = False,
        actor: str = "user",
    ) -> dict[str, Any]:
        """Replace an installed skill when upstream content changed."""
        target_name = _safe_skill_name(name)
        entry: LockEntry | None = self.lock.load().get(target_name)
        if entry is None:
            raise HubInstallRefused("skill is not installed through the hub")
        target = self.skills_root / target_name
        if not target.is_dir() or target.is_symlink() or _tree_has_symlink(target):
            raise HubInstallRefused("installed skill directory is missing or unsafe")
        skill = await self.resolve(target_name, source=source or entry.source)
        selected_source = self._source_for(skill.source)
        bundle = await self._fetch_bundle(selected_source, skill)
        files = self._validate_bundle(bundle.files)
        payload_digest = bundle_digest(files)
        if payload_digest == entry.digest:
            return {
                "status": "unchanged",
                "name": target_name,
                "digest": payload_digest,
                "source": skill.source,
            }
        revision = await self._revision(selected_source, skill.id, payload_digest)
        staging, skill_dir, version, _ = await self._stage(
            files, target_name, allow_caution=allow_caution,
        )
        old_dir = self.quarantine_root / f"old-{uuid.uuid4().hex}"
        try:
            os.replace(target, old_dir)
        except OSError as exc:
            self._cleanup(staging)
            raise HubInstallRefused("could not move the old skill aside") from exc
        try:
            os.replace(skill_dir, target)
        except OSError as exc:
            try:
                os.replace(old_dir, target)
            except OSError:
                self._cleanup(old_dir)
            self._cleanup(staging)
            raise HubInstallRefused("could not publish the updated skill") from exc
        try:
            lock_entry = self.lock.record(
                target,
                name=target_name,
                version=version or bundle.skill.version or "0.0.0",
                source=skill.source,
                revision=revision,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            try:
                os.replace(target, staging / "new-failed")
                os.replace(old_dir, target)
            except OSError:
                self._cleanup(old_dir)
            self._cleanup(staging)
            raise HubError(
                "skill updated but the lockfile could not be written; rolled back",
                code="lockfile_failed",
                details={"error": str(exc)},
            ) from exc
        try:
            self.ledger.append(
                target_name,
                "update",
                source=self._provenance_source(skill, selected_source),
                source_url=skill.download_url or skill.id,
                revision=revision,
                digest=payload_digest,
                actor=actor,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            try:
                os.replace(target, staging / "new-failed")
                os.replace(old_dir, target)
                self.lock.upsert(entry)
            except (OSError, ValueError, RuntimeError):
                self._cleanup(old_dir)
            self._cleanup(staging)
            raise HubError(
                "skill updated but provenance could not be recorded; rolled back",
                code="provenance_failed",
                details={"error": str(exc)},
            ) from exc
        self._cleanup(old_dir)
        self._cleanup(staging)
        return {
            "status": "updated",
            "name": target_name,
            "version": lock_entry.version,
            "digest": payload_digest,
            "source": skill.source,
            "revision": revision,
            "path": str(target),
        }

    def uninstall(self, name: str) -> dict[str, Any]:
        """Delete ``skills_root/<name>`` and append an uninstall provenance record."""
        target_name = _safe_skill_name(name)
        target = self.skills_root / target_name
        entry = self.lock.load().get(target_name)
        provenance = self.ledger.latest(target_name)
        if entry is None and provenance is None:
            return {"status": "not_installed", "name": target_name}
        if target.is_symlink():
            raise HubInstallRefused("refusing to remove a symlinked skill directory")
        if target.exists() and not target.is_dir():
            raise HubInstallRefused("refusing to remove a non-directory skill target")
        source_kind = self.ledger.classify(target_name)
        if source_kind == "unknown":
            source_kind = self._provenance_source_name(entry.source if entry else "hub")
        if target.is_dir():
            try:
                shutil.rmtree(target)
            except OSError as exc:
                raise HubError(
                    f"could not remove skill directory: {target_name}",
                    code="uninstall_failed",
                    details={"error": str(exc)},
                ) from exc
        self.lock.remove(target_name)
        self.ledger.append(
            target_name,
            "uninstall",
            source=source_kind,
            revision=entry.revision if entry else "",
            digest=entry.digest if entry else "",
            actor="user",
        )
        return {"status": "uninstalled", "name": target_name}

    def status(self) -> dict[str, Any]:
        """Installed lock entries plus leftover quarantine directories."""
        entries = self.lock.load()
        installed: list[dict[str, Any]] = []
        for name in sorted(entries):
            entry = entries[name]
            if not (self.skills_root / name).is_dir():
                continue
            installed.append({
                "name": name,
                "version": entry.version,
                "digest": entry.digest,
                "source": entry.source,
            })
        quarantine: list[str] = []
        if self.quarantine_root.is_dir():
            try:
                quarantine = sorted(path.name for path in self.quarantine_root.iterdir())
            except OSError:
                quarantine = []
        return {
            "installed": installed,
            "lock_entries": len(entries),
            "quarantine": quarantine,
        }
