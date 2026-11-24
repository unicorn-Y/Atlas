"""Install-script authorization for plugin installs.

Ported from DSH ``packages/boot/plugin-manager/src/build-approval.ts`` and
``install-spec.ts`` (baseline 2e39e704; the rc.5 comparison changed neither
file). DSH keeps the decision in the profile's ``pnpm-workspace.yaml`` under
``allowBuilds``: an unapproved package is the reserved value
``set this to true or false``, and approving it flips the value to ``true``.
Atlas' profile directory is the per-profile directory below the plugin state
root; see :meth:`atlas.plugins.runtime.PluginRuntime.build_approval_policy`.

This store is deliberately independent of ``HookStore``'s
``hooks.trust.json``: approving an install script never grants runtime hook
trust, and reviewing a hook never approves a package build.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

import yaml

from atlas import atomic_io

#: Value pnpm leaves for a build script that still needs a decision.
UNDECIDED_BUILD = "set this to true or false"

#: File that records the decision, matching DSH and a pnpm workspace profile.
POLICY_FILENAME = "pnpm-workspace.yaml"

#: Package lifecycle hooks an install may execute. ``build`` is not a pnpm
#: lifecycle hook, but DSH's install authorization treats it as one, so the
#: gate is conservative here too.
LIFECYCLE_SCRIPTS = ("preinstall", "install", "postinstall", "prepare", "build")

PACKAGE_NAME_MAX_LENGTH = 214

_GIT_SHORTHAND = re.compile(r"^(github|gitlab|bitbucket|gist):", re.IGNORECASE)
_GIT_URL = re.compile(r"^(?:git(?:\+[a-z]+)?://|ssh://|git@[^:]+:)", re.IGNORECASE)
#: Atlas already treats any HTTP(S) address as a git source, so unlike DSH this
#: accepts a repository with one path segment as well as a forge's owner/repo.
_HOSTED_REPOSITORY_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
#: Atlas also accepts pnpm's GitHub shorthand ``owner/repository``.
_OWNER_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:#.*)?$")
_TARBALL_SPEC = re.compile(r"\.(?:tgz|tar\.gz)(?:#.*)?$", re.IGNORECASE)
_PACKAGE_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")
_GIT_SHORTHAND_HOSTS = {
    "github": "github.com",
    "gitlab": "gitlab.com",
    "bitbucket": "bitbucket.org",
    "gist": "gist.github.com",
}
_SECRET_QUERY_KEY = re.compile(
    r"(?:^|[_-])(?:access[_-]?token|auth(?:orization)?|token|api[_-]?key|apikey"
    r"|secret|password|passwd|pwd|credential(?:s)?|private[_-]?token|pat)(?:$|[_-])",
    re.IGNORECASE,
)
_IGNORED_BUILDS = re.compile(r"\bIgnored build scripts:\s*([^\r\n]+)")
_GIT_DEP_PREPARE = re.compile(
    r"ERR_PNPM_GIT_DEP_PREPARE_NOT_ALLOWED[\s\S]*?^allowBuilds:\s*\r?\n"
    r"[ \t]+(.+?):\s*true\s*$",
    re.MULTILINE,
)
_BUILD_NAME = re.compile(r"(@[A-Za-z0-9._-]+/[A-Za-z0-9._-]+|[A-Za-z0-9._-]+)(?:@[^\s,]+)?")
_PROFILE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


class InvalidInstallSpecError(ValueError):
    """A spec neither pnpm nor the registry would take."""

    def __init__(self, spec: str, reason: str) -> None:
        super().__init__(f"plugin-manager: {reason}: {spec}")
        self.name = "InvalidInstallSpecError"
        self.spec = spec
        self.reason = reason


class StaleBuildApprovalError(ValueError):
    """An approval names a package that is no longer awaiting a decision."""

    code = "stale-approval"

    def __init__(self, names: list[str]) -> None:
        super().__init__("plugin-manager: stale build approval: " + ", ".join(names))
        self.name = "StaleBuildApprovalError"
        self.names = list(names)


@dataclass(frozen=True, slots=True)
class ParsedInstallSpec:
    """One install spec read into its form and the parts an inspection needs."""

    kind: Literal["registry", "path", "tarball", "git"]
    spec: str
    name: str | None = None
    range: str | None = None
    path: str | None = None
    host: str | None = None


def _invalid(spec: str, reason: str) -> InvalidInstallSpecError:
    return InvalidInstallSpecError(spec, reason)


def _is_absolute_path(value: str) -> bool:
    return bool(_WINDOWS_ABSOLUTE.match(value)) or os.path.isabs(value)


def _git_host(spec: str) -> str:
    shorthand = _GIT_SHORTHAND.match(spec)
    if shorthand is not None:
        return _GIT_SHORTHAND_HOSTS.get(shorthand.group(1).lower(), "")
    scp = re.match(r"^git@([^:]+):", spec, re.IGNORECASE)
    if scp is not None:
        return scp.group(1).lower()
    if _OWNER_REPOSITORY.match(spec):
        return "github.com"
    value = re.sub(r"^git\+", "", spec, flags=re.IGNORECASE)
    try:
        return urlsplit(value).netloc.rsplit("@", 1)[-1]
    except ValueError:
        return ""


def parse_install_spec(raw: str) -> ParsedInstallSpec:
    """Read a spec into its form before pnpm or git sees it.

    Raises :class:`InvalidInstallSpecError` for an empty spec, a relative local
    path, a registry name the registry would refuse, or a URL that is neither a
    git repository nor a tarball.
    """
    spec = str(raw).strip()
    if spec == "":
        raise _invalid(spec, "the package spec must not be empty")
    path = re.sub(r"^(?:file|link):", "", spec, count=1, flags=re.IGNORECASE)
    if path != spec or _is_absolute_path(path):
        if not _is_absolute_path(path):
            raise _invalid(spec, "a local path must be absolute")
        if _TARBALL_SPEC.search(path):
            return ParsedInstallSpec("tarball", spec, path=path)
        return ParsedInstallSpec("path", spec, path=path)
    if re.match(r"^\.{1,2}(?:[\\/]|$)", spec):
        raise _invalid(spec, "a local path must be absolute")
    is_git = bool(
        _GIT_SHORTHAND.match(spec)
        or _GIT_URL.match(spec)
        or _HOSTED_REPOSITORY_URL.match(spec)
        or _OWNER_REPOSITORY.match(spec)
    )
    if is_git and not _TARBALL_SPEC.search(spec):
        return ParsedInstallSpec("git", spec, host=_git_host(spec))
    if re.match(r"^https?://", spec, re.IGNORECASE):
        if _TARBALL_SPEC.search(spec):
            try:
                host = urlsplit(spec).netloc
            except ValueError:
                host = ""
            return ParsedInstallSpec("tarball", spec, host=host)
        raise _invalid(spec, "a URL must point at a git repository or a tarball")
    at = spec.find("@", 1)
    name = spec if at == -1 else spec[:at]
    version_range = None if at == -1 else spec[at + 1:]
    if len(name) > PACKAGE_NAME_MAX_LENGTH or not _PACKAGE_NAME.match(name):
        raise _invalid(spec, "not a package name the registry accepts")
    if version_range == "":
        raise _invalid(spec, "a version after @ must not be empty")
    return ParsedInstallSpec("registry", spec, name=name, range=version_range)


def _query_has_secret(query: str) -> bool:
    try:
        pairs = parse_qs(query, keep_blank_values=True)
    except ValueError:
        return False
    return any(_SECRET_QUERY_KEY.search(str(key)) for key in pairs)


def carries_credential(spec: str) -> bool:
    """Whether a git/URL spec embeds a password, token, or query secret.

    Such a spec is refused before it can reach git or pnpm, so the credential
    never becomes a pending-build key or a policy-file value.
    """
    value = str(spec).strip()
    if value == "":
        return False
    candidate = re.sub(r"^git\+", "", value, flags=re.IGNORECASE)
    url_match = re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", candidate)
    if url_match is not None:
        try:
            parts = urlsplit(url_match.group(0))
        except ValueError:
            parts = None
        if parts is not None:
            if parts.password is not None:
                return True
            if parts.username and parts.scheme.lower() in {"http", "https"}:
                return True
            if parts.query and _query_has_secret(parts.query):
                return True
    # A password in a scheme-less address, ``user:pass@host/repo``.
    if re.search(r"(?:^|[/@])[^/\s:@]+:[^/\s@]+@", candidate):
        return True
    if "?" in candidate:
        query = candidate.split("?", 1)[1].split("#", 1)[0]
        if _query_has_secret(query):
            return True
    # A pnpm allowBuilds key may prefix the repository with a subdirectory.
    at = candidate.find("@git+")
    if at != -1:
        return carries_credential(candidate[at + 1:])
    return False


def _clean_build_name(value: str) -> str:
    text = value.strip().strip("`'\" ").lstrip("\u251c\u2514\u2500* ").strip()
    match = _BUILD_NAME.search(text)
    # pnpm prints the ignored list as a sentence ("Ignored build scripts:
    # @scope/pkg."), so strip sentence punctuation the greedy name match keeps.
    # npm package names cannot end in a dot.
    name = match.group(1) if match is not None else text
    return name.rstrip(".;,:").strip()


def blocked_build_names(output: str) -> list[str]:
    """Package names a run reported as ignored build scripts or a refused git prepare.

    Exact keys only: wildcard patterns and any git key carrying a credential
    are excluded so neither broad rules nor secrets enter the pending list.
    """
    candidates: list[str] = []
    ignored = _IGNORED_BUILDS.search(output)
    if ignored is not None:
        candidates.extend(ignored.group(1).split(","))
    names: list[str] = []
    for raw in candidates:
        value = raw.strip().strip("`'\" ")
        # The wildcard and credential checks happen before version stripping:
        # cleaning would otherwise turn ``bad-name?`` into ``bad-name`` and
        # ``https://u:p@host@1.0`` into an innocent-looking ``https``.
        if not value or "*" in value or "?" in value or carries_credential(value):
            continue
        name = _clean_build_name(value)
        if name and name not in names:
            names.append(name)
    git_dep = _GIT_DEP_PREPARE.search(output)
    if git_dep is not None:
        # A git-prepare key is already the exact allowBuilds key, including a
        # subdirectory that may contain spaces; do not reduce it to one token.
        key = git_dep.group(1).strip().strip("`'\" ")
        if key and "*" not in key and "?" not in key and not carries_credential(key):
            if key not in names:
                names.append(key)
    return names


def profile_slug(profile: str | None) -> str:
    """Normalize one profile name, refusing path separators and dot names."""
    value = str(profile or "default").strip()
    if not _PROFILE_NAME.fullmatch(value) or value in {".", ".."}:
        raise ValueError("profile must be a simple name")
    return value


def workspace_profile(workspace: str | None) -> str | None:
    """Stable profile name for a workspace path, so a workspace is isolated too."""
    if not workspace:
        return None
    import hashlib

    resolved = str(Path(workspace).expanduser().resolve()).lower()
    return "workspace-" + hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        deadline = time.monotonic() + 60
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _check_allow_builds_anchors(node: Any) -> None:
    if node is None:
        return
    if getattr(node, "anchor", None):
        raise ValueError("allowBuilds must not contain YAML anchors or aliases")
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            _check_allow_builds_anchors(key)
            _check_allow_builds_anchors(value)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _check_allow_builds_anchors(child)


class BuildApprovalPolicy:
    """The per-profile ``allowBuilds`` policy and its atomic persistence."""

    def __init__(self, profile_dir: str | Path) -> None:
        self.profile_dir = Path(profile_dir)
        self.path = self.profile_dir / POLICY_FILENAME

    def _load(self) -> tuple[dict[str, Any], list[str], list[str]]:
        if not self.path.exists():
            return {}, [], []
        text = self.path.read_text(encoding="utf-8")
        if not text.strip():
            return {}, [], []
        try:
            data = yaml.safe_load(text)
            document = yaml.compose(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"{POLICY_FILENAME} is not valid YAML: {exc}") from exc
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError(f"{POLICY_FILENAME} must be a YAML mapping")
        builds = data.get("allowBuilds")
        if builds is not None and not isinstance(builds, dict):
            raise ValueError("allowBuilds must be a YAML mapping")
        if document is not None and isinstance(document, yaml.MappingNode):
            for key, value in document.value:
                if isinstance(key, yaml.ScalarNode) and key.value == "allowBuilds":
                    _check_allow_builds_anchors(value)
        if not isinstance(builds, dict):
            return data, [], []
        keys = [key for key in builds if isinstance(key, str)]
        pending = [
            key for key in keys
            if not re.search(r"[*?]", key) and builds.get(key) == UNDECIDED_BUILD
        ]
        return data, pending, keys

    def _write_atomic(self, data: dict[str, Any]) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.profile_dir, 0o700)
        except OSError:
            pass
        payload = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{POLICY_FILENAME}.", suffix=".tmp", dir=str(self.profile_dir),
        )
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
                try:
                    os.fchmod(stream.fileno(), 0o600)
                except (AttributeError, OSError):
                    pass
            atomic_io.atomic_replace(temp, self.path)
            if os.name != "nt":
                try:
                    dir_fd = os.open(self.profile_dir, os.O_RDONLY)
                except OSError:
                    pass
                else:
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    @contextmanager
    def _locked(self):
        with _thread_lock(self.path):
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_name(f"{POLICY_FILENAME}.lock")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                _lock_fd(fd)
                yield
            finally:
                _unlock_fd(fd)
                os.close(fd)

    @property
    def pending(self) -> list[str]:
        """Exact ``allowBuilds`` keys awaiting a decision, in file order."""
        return self._load()[1]

    @property
    def pending_build_names(self) -> list[str]:
        return self.pending

    @property
    def keys(self) -> list[str]:
        return self._load()[2]

    @property
    def approved(self) -> list[str]:
        data = self._load()[0]
        builds = data.get("allowBuilds")
        if not isinstance(builds, dict):
            return []
        return [key for key, value in builds.items() if isinstance(key, str) and value is True]

    def is_approved(self, name: str) -> bool:
        data = self._load()[0]
        builds = data.get("allowBuilds")
        return isinstance(builds, dict) and builds.get(name) is True

    def record(self, names: list[str] | tuple[str, ...]) -> list[str]:
        """Record names as undecided without running scripts; return the pending list."""
        normalized: list[str] = []
        for raw in names:
            name = str(raw).strip()
            if not name:
                continue
            if "*" in name or "?" in name:
                raise ValueError("build names must be exact package names")
            if carries_credential(name):
                raise ValueError("build names must not carry credentials")
            if name not in normalized:
                normalized.append(name)
        with self._locked():
            data, _pending, keys = self._load()
            builds = data.get("allowBuilds")
            if not isinstance(builds, dict):
                builds = {}
                data["allowBuilds"] = builds
            known = set(keys)
            added = [name for name in normalized if name not in known]
            for name in added:
                builds[name] = UNDECIDED_BUILD
            if added:
                self._write_atomic(data)
            return [
                key for key in builds
                if isinstance(key, str) and not re.search(r"[*?]", key)
                and builds.get(key) == UNDECIDED_BUILD
            ]

    def record_pending_builds(self, output: str) -> list[str]:
        """Record the build scripts a failed run reported as blocked."""
        return self.record(blocked_build_names(output))

    def approve_builds(self, names: list[str] | tuple[str, ...]) -> list[str]:
        """Flip pending names to ``true``; refuse if any name is no longer pending."""
        normalized: list[str] = []
        for raw in names:
            name = str(raw).strip()
            if not name:
                continue
            if name not in normalized:
                normalized.append(name)
        with self._locked():
            data, pending, _keys = self._load()
            stale = [name for name in normalized if name not in pending]
            if stale:
                raise StaleBuildApprovalError(stale)
            if not normalized:
                return self.approved
            builds = data.get("allowBuilds")
            if not isinstance(builds, dict):
                raise StaleBuildApprovalError(normalized)
            for name in normalized:
                builds[name] = True
            self._write_atomic(data)
            return [
                key for key, value in builds.items()
                if isinstance(key, str) and value is True
            ]


def read_policy(profile_dir: str | Path) -> BuildApprovalPolicy:
    """Open the policy for one profile directory; it is created on first write."""
    return BuildApprovalPolicy(profile_dir)


def record_pending_builds(
    profile_dir: str | Path, output: str = "", *, names: list[str] | None = None,
) -> list[str]:
    """Record blocked names (from ``output`` or ``names``) and return every pending key."""
    policy = read_policy(profile_dir)
    return policy.record(names if names is not None else blocked_build_names(output))


def approve_builds(profile_dir: str | Path, names: list[str] | tuple[str, ...]) -> list[str]:
    """Approve exact pending names in one profile; atomic across concurrent writers."""
    return read_policy(profile_dir).approve_builds(names)


_APPROVAL_STEP = (
    "Ask the user whether to allow the install scripts of {names}; if approved, "
    "POST those names to the install build approval route for this profile, then "
    "retry the install."
)


def with_next_step(result: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an install/change result with the model's next step.

    Mirrors DSH's ``withNextStep``: ``applied`` is authoritative and unchanged;
    a blocked/awaiting result names the pending builds and the approval action.
    """
    outcome = dict(result)
    application = str(outcome.get("application") or "")
    status = str(outcome.get("status") or "")
    pending = outcome.get("pendingBuilds") or outcome.get("approvalRequired") or []
    if pending or status in {"awaiting_approval", "blocked"} or outcome.get("approvalRequired"):
        names = ", ".join(str(name) for name in pending) or "the requested package"
        outcome.setdefault("application", "blocked")
        outcome["nextStep"] = _APPROVAL_STEP.format(names=names)
        return outcome
    if application == "applied" or (status in {"completed", "applied"} and application == ""):
        return outcome
    if application == "cancelled" or status == "cancelled":
        outcome["nextStep"] = (
            "The installation was cancelled and its files restored; nothing changed."
        )
    elif application == "overridden":
        outcome["nextStep"] = (
            "Saved, but a higher-priority layer such as the agent preset overrides it; "
            "tell the user it is not in effect."
        )
    elif application == "restart-required":
        reason = str(outcome.get("restartReason") or "")
        suffix = f": {reason}" if reason else ""
        outcome["nextStep"] = f"Tell the user to restart Atlas to apply this change{suffix}."
    elif application == "failed" or status == "failed":
        error = str(outcome.get("error") or outcome.get("code") or "")
        if error == "invalid-spec":
            outcome["nextStep"] = (
                "Retry with an npm package name, a git URL, a tarball URL, or an absolute "
                "local directory."
            )
        elif error in {"build-blocked", "build_blocked", "approved_build_failed"}:
            outcome["nextStep"] = _APPROVAL_STEP.format(names="the reported packages")
        else:
            outcome["nextStep"] = (
                "Report the diagnostic to the user; retry only after its cause is addressed."
            )
    return outcome
