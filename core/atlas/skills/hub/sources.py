"""Skills Hub source adapter protocol and the built-in adapters.

Every adapter is a *discovery transport* only.  It returns metadata plus text
files; it never installs, audits, lints or writes to a skill directory.  All
remote ids/paths are validated before a URL is built, response bodies are size
capped, and only ``http``/``https`` URLs on the index origin are accepted.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen

import yaml

from atlas.skills.hub.models import (
    TRUST_LEVELS,
    HubBundle,
    HubNotFound,
    HubSkill,
    HubSourceError,
    bundle_digest,
    content_bytes,
    validate_rel_path,
    validate_skill_id,
)

MAX_FILE_BYTES = 2_000_000
MAX_BUNDLE_BYTES = 10_000_000
MAX_HTTP_BYTES = 12_000_000
_HTTP_TIMEOUT = 20.0
_IGNORED_DIRS = frozenset({
    "__pycache__", ".git", "node_modules", ".venv", "venv", ".pytest_cache",
    ".mypy_cache", ".ruff_cache",
})
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL
)

HttpGet = Callable[[str], tuple[int, bytes]]


def _resolve_trust(name: str, explicit: str | None) -> str:
    if explicit is not None:
        if explicit not in TRUST_LEVELS:
            raise ValueError(f"invalid trust level: {explicit!r}")
        return explicit
    lowered = name.casefold()
    if "official" in lowered:
        return "official"
    if "verified" in lowered:
        return "verified"
    if lowered == "unknown":
        return "unknown"
    return "community"


def stdlib_http_get(url: str) -> tuple[int, bytes]:
    """Default HTTP GET using only the standard library."""
    request = Request(url, headers={"User-Agent": "AtlasSkillsHub/1.0"})
    try:
        with urlopen(request, timeout=_HTTP_TIMEOUT) as response:
            status = int(getattr(response, "status", 200))
            body = response.read(MAX_HTTP_BYTES + 1)
    except HTTPError as exc:
        try:
            body = exc.read(MAX_HTTP_BYTES + 1)
        except (OSError, ValueError):
            body = b""
        return int(exc.code), body
    except (URLError, OSError, ValueError) as exc:
        raise HubSourceError(f"HTTP GET failed: {url}", details={"error": str(exc)}) from exc
    if len(body) > MAX_HTTP_BYTES:
        raise HubSourceError(f"HTTP response exceeds size limit: {url}")
    return status, body


async def _http(http_get: HttpGet, url: str) -> tuple[int, bytes]:
    return await asyncio.to_thread(http_get, url)


async def _get_json(http_get: HttpGet, url: str) -> dict[str, Any]:
    status, body = await _http(http_get, url)
    if status != 200:
        raise HubSourceError(f"HTTP {status} for {url}")
    if len(body) > MAX_HTTP_BYTES:
        raise HubSourceError(f"HTTP response exceeds size limit: {url}")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HubSourceError(f"HTTP response is not UTF-8: {url}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HubSourceError(f"HTTP response is not valid JSON: {url}") from exc
    if not isinstance(data, dict):
        raise HubSourceError(f"HTTP response JSON must be an object: {url}")
    return data


@runtime_checkable
class HubSource(Protocol):
    """Discovery transport contract implemented by every hub source."""

    name: str
    trust_level: str

    async def search(self, query: str, limit: int = 20) -> list[HubSkill]:
        """Return search hits; raising signals a failed source, not a failed search."""

    async def fetch(self, skill_id: str) -> HubBundle:
        """Download one skill bundle by source-specific id."""

    async def revisions(self, skill_id: str) -> str | None:
        """Cheap upstream revision for update checks, or None when unknown."""


# ---------------------------------------------------------------------------
# Shared validation
# ---------------------------------------------------------------------------

def _validate_http_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"URL must be absolute http(s): {url!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"URL must not embed credentials: {url!r}")
    return url


def _safe_join(base_url: str, relative: str) -> str:
    if not isinstance(relative, str) or not relative.strip() or relative != relative.strip():
        raise HubSourceError("bundle path is empty or padded")
    if "\\" in relative or "\x00" in relative:
        raise HubSourceError(f"unsafe bundle path: {relative!r}")
    decoded = unquote(relative)
    if decoded.startswith("/") or "://" in decoded:
        raise HubSourceError(f"unsafe bundle path: {relative!r}")
    parts = decoded.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise HubSourceError(f"unsafe bundle path: {relative!r}")
    joined = urljoin(base_url, relative)
    try:
        _validate_http_url(joined)
    except ValueError as exc:
        raise HubSourceError(str(exc)) from exc
    base = urlsplit(base_url)
    target = urlsplit(joined)
    if (base.scheme.casefold(), base.netloc.casefold()) != (
        target.scheme.casefold(), target.netloc.casefold()
    ):
        raise HubSourceError("bundle URL escapes the source origin")
    if any(part == ".." for part in unquote(target.path).split("/")):
        raise HubSourceError("bundle URL contains traversal")
    return joined


def _safe_remote_url(value: str, index_url: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HubSourceError("download URL is empty")
    if "://" in value:
        try:
            _validate_http_url(value)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        base = urlsplit(index_url)
        target = urlsplit(value)
        if (base.scheme.casefold(), base.netloc.casefold()) != (
            target.scheme.casefold(), target.netloc.casefold()
        ):
            raise HubSourceError("download URL escapes the source origin")
        if any(part == ".." for part in unquote(target.path).split("/")):
            raise HubSourceError("download URL contains traversal")
        return value
    return _safe_join(index_url, value)


def _validate_bundle_files(raw_files: Any) -> dict[str, str]:
    if not isinstance(raw_files, dict) or not raw_files:
        raise HubSourceError("skill bundle must be a non-empty files object")
    files: dict[str, str] = {}
    folded: set[str] = set()
    total = 0
    for relative, content in raw_files.items():
        try:
            validate_rel_path(relative)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        if not isinstance(content, str):
            raise HubSourceError(f"bundle file must be text: {relative}")
        try:
            size = len(content_bytes(content))
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        if size > MAX_FILE_BYTES:
            raise HubSourceError(f"bundle file exceeds size limit: {relative}")
        total += size
        if total > MAX_BUNDLE_BYTES:
            raise HubSourceError("skill bundle exceeds size limit")
        key = relative.casefold()
        if key in folded:
            raise HubSourceError("skill bundle contains case-colliding paths")
        folded.add(key)
        files[relative] = content
    if "SKILL.md" not in files:
        raise HubSourceError("skill bundle is missing SKILL.md")
    return {relative: files[relative] for relative in sorted(files)}


def _frontmatter(content: str) -> dict[str, Any]:
    text = content.lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return {}
    try:
        parsed = yaml.safe_load(match.group(1))
    except (yaml.YAMLError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _frontmatter_tags(frontmatter: dict[str, Any]) -> tuple[str, ...]:
    tags = frontmatter.get("tags")
    if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags):
        return tuple(tags)
    return ()


def _meta_from_files(
    files: dict[str, str],
    *,
    fallback_name: str,
    source: str,
    trust_level: str,
    skill_id: str,
    download_url: str,
    revision: str,
    raw: dict[str, Any],
) -> HubSkill:
    frontmatter = _frontmatter(files.get("SKILL.md", ""))
    name = frontmatter.get("name")
    version = frontmatter.get("version")
    description = frontmatter.get("description")
    return HubSkill(
        id=skill_id,
        name=name if isinstance(name, str) and name.strip() else fallback_name,
        description=description if isinstance(description, str) else "",
        source=source,
        version=version if isinstance(version, str) else "",
        trust_level=trust_level,
        tags=_frontmatter_tags(frontmatter),
        download_url=download_url,
        digest=bundle_digest(files),
        verified=False,
        raw=dict(raw),
    )


@dataclass(frozen=True)
class _IndexItem:
    skill: HubSkill
    bundle_url: str
    inline_files: dict[str, str] | None


def _index_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise HubSourceError("index skill entry must be an object")
    skill_id = entry.get("id")
    name = entry.get("name")
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise HubSourceError("index skill entry has no id")
    if not isinstance(name, str) or not name.strip():
        raise HubSourceError(f"index skill entry {skill_id!r} has no name")
    try:
        validate_skill_id(skill_id)
    except ValueError as exc:
        raise HubSourceError(f"index skill entry has an unsafe id: {skill_id!r}") from exc
    description = entry.get("description", "")
    version = entry.get("version", "")
    digest = entry.get("digest", "")
    path = entry.get("path", "")
    download_url = entry.get("download_url", "")
    for field_name, value in (
        ("description", description), ("version", version), ("digest", digest),
        ("path", path), ("download_url", download_url),
    ):
        if not isinstance(value, str):
            raise HubSourceError(f"index skill entry {skill_id!r} has a non-string {field_name}")
    tags = entry.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise HubSourceError(f"index skill entry {skill_id!r} has invalid tags")
    inline_files = entry.get("files")
    if inline_files is not None:
        inline_files = _validate_bundle_files(inline_files)
    return {
        "id": skill_id,
        "name": name,
        "description": description,
        "version": version,
        "digest": digest,
        "path": path,
        "download_url": download_url,
        "tags": tuple(tags),
        "verified": bool(entry.get("verified", bool(digest))),
        "files": inline_files,
    }


def _index_skills(
    data: dict[str, Any],
    *,
    source: str,
    trust_level: str,
    index_url: str,
) -> list[_IndexItem]:
    raw_skills = data.get("skills")
    if not isinstance(raw_skills, list):
        raise HubSourceError("skill index must contain a skills array")
    items: list[_IndexItem] = []
    for raw_entry in raw_skills:
        entry = _index_entry(raw_entry)
        bundle_url = ""
        if entry["download_url"]:
            bundle_url = _safe_remote_url(entry["download_url"], index_url)
        elif entry["path"]:
            bundle_url = _safe_join(index_url, entry["path"])
        skill = HubSkill(
            id=entry["id"],
            name=entry["name"],
            description=entry["description"],
            source=source,
            version=entry["version"],
            trust_level=trust_level,
            tags=entry["tags"],
            download_url=bundle_url,
            digest=entry["digest"],
            verified=entry["verified"],
            raw={
                "index_url": index_url,
                "path": entry["path"],
            },
        )
        items.append(_IndexItem(
            skill=skill,
            bundle_url=bundle_url,
            inline_files=entry["files"],
        ))
    return items


def _matches(skill: HubSkill, query: str) -> bool:
    lowered = query.strip().casefold()
    if not lowered:
        return True
    haystack = " ".join((
        skill.name, skill.description, skill.id, " ".join(skill.tags),
    )).casefold()
    return lowered in haystack


class StaticIndexSource:
    """A JSON index served over HTTP; bundles are sibling JSON documents."""

    def __init__(
        self,
        name: str,
        index_url: str,
        *,
        http_get: HttpGet | None = None,
        trust_level: str | None = None,
    ) -> None:
        try:
            _validate_http_url(index_url)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        self.name = name
        self.index_url = index_url
        self.trust_level = _resolve_trust(name, trust_level)
        self._http_get = http_get or stdlib_http_get

    async def _items(self) -> list[_IndexItem]:
        data = await _get_json(self._http_get, self.index_url)
        return _index_skills(
            data,
            source=self.name,
            trust_level=self.trust_level,
            index_url=self.index_url,
        )

    async def search(self, query: str, limit: int = 20) -> list[HubSkill]:
        items = await self._items()
        return [item.skill for item in items if _matches(item.skill, query)][:max(1, limit)]

    async def _item(self, skill_id: str) -> _IndexItem:
        try:
            validate_skill_id(skill_id)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        for item in await self._items():
            if item.skill.id == skill_id:
                return item
        raise HubNotFound(f"skill id not found in {self.name}: {skill_id}")

    async def fetch(self, skill_id: str) -> HubBundle:
        item = await self._item(skill_id)
        if item.inline_files is not None:
            return HubBundle(skill=item.skill, files=item.inline_files)
        if not item.bundle_url:
            raise HubSourceError(f"index entry has no bundle path: {skill_id}")
        data = await _get_json(self._http_get, item.bundle_url)
        return HubBundle(
            skill=item.skill,
            files=_validate_bundle_files(data.get("files")),
        )

    async def revisions(self, skill_id: str) -> str | None:
        item = await self._item(skill_id)
        return item.skill.digest or None


class LocalIndexSource:
    """A JSON index stored on disk, for offline and test catalogs."""

    def __init__(
        self,
        name: str,
        index_path: Path,
        *,
        trust_level: str | None = None,
    ) -> None:
        self.name = name
        self.index_path = Path(index_path)
        self.root = self.index_path.parent
        self.trust_level = _resolve_trust(name, trust_level)

    def _load(self) -> dict[str, Any]:
        try:
            text = self.index_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise HubSourceError(f"cannot read local index: {self.index_path}") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HubSourceError(f"local index is not valid JSON: {self.index_path}") from exc
        if not isinstance(data, dict):
            raise HubSourceError("local index root must be an object")
        return data

    def _items(self) -> list[_IndexItem]:
        data = self._load()
        raw_skills = data.get("skills")
        if not isinstance(raw_skills, list):
            raise HubSourceError("local index must contain a skills array")
        items: list[_IndexItem] = []
        for raw_entry in raw_skills:
            entry = _index_entry(raw_entry)
            bundle_path = entry["path"] or entry["download_url"]
            if entry["files"] is not None:
                items.append(_IndexItem(
                    skill=HubSkill(
                        id=entry["id"], name=entry["name"], description=entry["description"],
                        source=self.name, version=entry["version"],
                        trust_level=self.trust_level, tags=entry["tags"],
                        download_url="", digest=entry["digest"], verified=entry["verified"],
                        raw={"index_path": str(self.index_path), "path": entry["path"]},
                    ),
                    bundle_url="",
                    inline_files=entry["files"],
                ))
                continue
            if not bundle_path:
                raise HubSourceError(f"local index entry has no bundle path: {entry['id']}")
            try:
                validate_rel_path(bundle_path)
            except ValueError as exc:
                raise HubSourceError(str(exc)) from exc
            target = self.root / bundle_path
            skill = HubSkill(
                id=entry["id"], name=entry["name"], description=entry["description"],
                source=self.name, version=entry["version"], trust_level=self.trust_level,
                tags=entry["tags"], download_url=str(target), digest=entry["digest"],
                verified=entry["verified"],
                raw={"index_path": str(self.index_path), "path": bundle_path},
            )
            items.append(_IndexItem(skill=skill, bundle_url=str(target), inline_files=None))
        return items

    def _bundle(self, item: _IndexItem) -> dict[str, str]:
        if item.inline_files is not None:
            return item.inline_files
        try:
            text = Path(item.bundle_url).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise HubSourceError(f"cannot read local bundle: {item.bundle_url}") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HubSourceError(f"local bundle is not valid JSON: {item.bundle_url}") from exc
        if not isinstance(data, dict):
            raise HubSourceError("local bundle root must be an object")
        return _validate_bundle_files(data.get("files"))

    async def search(self, query: str, limit: int = 20) -> list[HubSkill]:
        return [item.skill for item in self._items() if _matches(item.skill, query)][
            :max(1, limit)
        ]

    def _item(self, skill_id: str) -> _IndexItem:
        try:
            validate_skill_id(skill_id)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        for item in self._items():
            if item.skill.id == skill_id:
                return item
        raise HubNotFound(f"skill id not found in {self.name}: {skill_id}")

    async def fetch(self, skill_id: str) -> HubBundle:
        item = self._item(skill_id)
        return HubBundle(skill=item.skill, files=self._bundle(item))

    async def revisions(self, skill_id: str) -> str | None:
        return self._item(skill_id).skill.digest or None


def _decode_local_bytes(data: bytes) -> str:
    if b"\x00" in data[:8192]:
        return "base64:" + base64.b64encode(data).decode("ascii")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return "base64:" + base64.b64encode(data).decode("ascii")


def _collect_local_files(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    total = 0
    if not root.is_dir():
        raise HubNotFound(f"skill directory not found: {root}")
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(directory)
        safe_dirs: list[str] = []
        for dirname in sorted(dirnames):
            candidate = current / dirname
            if dirname in _IGNORED_DIRS:
                continue
            if candidate.is_symlink():
                raise HubSourceError("local skill tree contains a symlinked directory")
            safe_dirs.append(dirname)
        dirnames[:] = safe_dirs
        for filename in sorted(filenames):
            candidate = current / filename
            if candidate.is_symlink():
                raise HubSourceError("local skill tree contains a symlinked file")
            relative = candidate.relative_to(root).as_posix()
            try:
                validate_rel_path(relative)
            except ValueError as exc:
                raise HubSourceError(str(exc)) from exc
            try:
                data = candidate.read_bytes()
            except OSError as exc:
                raise HubSourceError(f"cannot read local skill file: {relative}") from exc
            if len(data) > MAX_FILE_BYTES:
                raise HubSourceError(f"local skill file exceeds size limit: {relative}")
            total += len(data)
            if total > MAX_BUNDLE_BYTES:
                raise HubSourceError("local skill bundle exceeds size limit")
            files[relative] = _decode_local_bytes(data)
    if "SKILL.md" not in files:
        raise HubNotFound(f"skill directory has no SKILL.md: {root}")
    return {relative: files[relative] for relative in sorted(files)}


class DirectorySource:
    """A local directory whose immediate subdirectories are skills."""

    def __init__(
        self,
        name: str,
        root: Path,
        *,
        trust_level: str | None = None,
    ) -> None:
        self.name = name
        self.root = Path(root).resolve()
        self.trust_level = _resolve_trust(name, trust_level)

    def _skill_dirs(self) -> list[Path]:
        if not self.root.is_dir():
            raise HubSourceError(f"skill directory does not exist: {self.root}")
        try:
            entries = sorted(self.root.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            raise HubSourceError(f"cannot list skill directory: {self.root}") from exc
        return [
            entry for entry in entries
            if entry.is_dir()
            and not entry.is_symlink()
            and not entry.name.startswith(".")
            and entry.name not in _IGNORED_DIRS
            and (entry / "SKILL.md").is_file()
        ]

    def _search_meta(self, directory: Path) -> HubSkill:
        content = ""
        try:
            content = (directory / "SKILL.md").read_text(
                encoding="utf-8-sig", errors="replace"
            )
        except OSError:
            content = ""
        return _meta_from_files(
            {"SKILL.md": content},
            fallback_name=directory.name,
            source=self.name,
            trust_level=self.trust_level,
            skill_id=directory.name,
            download_url="",
            revision="",
            raw={"directory": str(directory)},
        )

    async def search(self, query: str, limit: int = 20) -> list[HubSkill]:
        results = [
            skill for skill in (self._search_meta(path) for path in self._skill_dirs())
            if _matches(skill, query)
        ]
        return results[:max(1, limit)]

    async def fetch(self, skill_id: str) -> HubBundle:
        try:
            validate_skill_id(skill_id)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        if "/" in skill_id:
            raise HubSourceError("directory source ids must be a single directory name")
        candidate = self.root / skill_id
        if candidate.is_symlink():
            raise HubSourceError("directory source refuses a symlinked skill")
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise HubSourceError(f"cannot resolve skill directory: {skill_id}") from exc
        if not resolved.is_relative_to(self.root):
            raise HubSourceError("skill directory escapes the source root")
        files = _collect_local_files(resolved)
        skill = _meta_from_files(
            files,
            fallback_name=skill_id,
            source=self.name,
            trust_level=self.trust_level,
            skill_id=skill_id,
            download_url="",
            revision="",
            raw={"directory": str(resolved)},
        )
        return HubBundle(skill=skill, files=files)

    async def revisions(self, skill_id: str) -> str | None:
        bundle = await self.fetch(skill_id)
        return bundle.digest


class GitHubSource:
    """GitHub repository source using the git tree API plus raw file fetches."""

    def __init__(
        self,
        name: str,
        *,
        api_base: str = "https://api.github.com",
        http_get: HttpGet | None = None,
        owner: str,
        repo: str,
        path: str = "",
        ref: str = "main",
        raw_base: str | None = None,
        trust_level: str | None = None,
    ) -> None:
        try:
            _validate_http_url(api_base)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        for label, value in (("owner", owner), ("repo", repo), ("ref", ref)):
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or "\\" in value
                or ".." in value.split("/")
                or re.search(r"[\x00-\x1f\x7f]", value) is not None
            ):
                raise HubSourceError(f"unsafe GitHub {label}: {value!r}")
        cleaned_path = path.strip("/")
        if cleaned_path:
            try:
                validate_rel_path(cleaned_path)
            except ValueError as exc:
                raise HubSourceError(str(exc)) from exc
        self.name = name
        self.api_base = api_base.rstrip("/")
        self.owner = owner
        self.repo = repo
        self.path = cleaned_path
        self.ref = ref
        self.trust_level = _resolve_trust(name, trust_level)
        self._http_get = http_get or stdlib_http_get
        if raw_base is None:
            self.raw_base = (
                "https://raw.githubusercontent.com"
                if self.api_base == "https://api.github.com"
                else f"{self.api_base}/raw"
            )
        else:
            self.raw_base = raw_base.rstrip("/")

    def _tree_url(self) -> str:
        owner = quote(self.owner, safe="")
        repo = quote(self.repo, safe="")
        ref = quote(self.ref, safe="/")
        return f"{self.api_base}/repos/{owner}/{repo}/git/trees/{ref}?recursive=1"

    def _raw_url(self, path: str) -> str:
        return (
            f"{self.raw_base}/{quote(self.owner, safe='')}/{quote(self.repo, safe='')}"
            f"/{quote(self.ref, safe='/')}/{quote(path, safe='/')}"
        )

    def _contents_url(self, path: str) -> str:
        return (
            f"{self.api_base}/repos/{quote(self.owner, safe='')}/{quote(self.repo, safe='')}"
            f"/contents/{quote(path, safe='/')}?ref={quote(self.ref, safe='')}"
        )

    async def _read_file(self, path: str, *, text: bool) -> bytes | str:
        """Fetch one repo file from raw content, falling back to the contents API."""
        status, body = await _http(self._http_get, self._raw_url(path))
        if status == 404:
            data = await _get_json(self._http_get, self._contents_url(path))
            encoded = data.get("content")
            if not isinstance(encoded, str):
                raise HubSourceError(f"GitHub contents response has no content: {path}")
            try:
                body = base64.b64decode(encoded)
            except (binascii.Error, ValueError) as exc:
                raise HubSourceError(f"GitHub contents response is not base64: {path}") from exc
            status = 200
        if status != 200:
            raise HubSourceError(f"HTTP {status} for GitHub file: {path}")
        if len(body) > MAX_HTTP_BYTES:
            raise HubSourceError(f"GitHub file exceeds size limit: {path}")
        if not text:
            return body
        try:
            return body.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise HubSourceError(f"GitHub file is not UTF-8: {path}") from exc

    async def _tree(self) -> tuple[str, list[dict[str, str]]]:
        data = await _get_json(self._http_get, self._tree_url())
        if data.get("truncated") is True:
            raise HubSourceError("GitHub tree response is truncated; refusing a partial bundle")
        raw_tree = data.get("tree")
        if not isinstance(raw_tree, list):
            raise HubSourceError("GitHub tree response has no tree array")
        entries: list[dict[str, str]] = []
        for item in raw_tree:
            if not isinstance(item, dict):
                raise HubSourceError("GitHub tree entry must be an object")
            path = item.get("path")
            entry_type = item.get("type")
            mode = item.get("mode", "")
            if not isinstance(path, str) or not isinstance(entry_type, str):
                raise HubSourceError("GitHub tree entry is malformed")
            entries.append({
                "path": path,
                "type": entry_type,
                "mode": mode if isinstance(mode, str) else "",
            })
        sha = data.get("sha")
        return (sha if isinstance(sha, str) else ""), entries

    def _skill_dirs(self, entries: list[dict[str, str]]) -> list[str]:
        dirs: list[str] = []
        for entry in entries:
            if entry["type"] != "blob" or not entry["path"].endswith("SKILL.md"):
                continue
            path = entry["path"]
            if path != "SKILL.md" and not path.endswith("/SKILL.md"):
                continue
            directory = path[: -len("/SKILL.md")] if path != "SKILL.md" else ""
            if any(part in _IGNORED_DIRS for part in directory.split("/") if part):
                continue
            if self.path and not (
                directory == self.path or directory.startswith(f"{self.path}/")
            ):
                continue
            if directory:
                try:
                    validate_rel_path(directory)
                except ValueError as exc:
                    raise HubSourceError(str(exc)) from exc
            dirs.append(directory)
        return sorted(set(dirs))

    def _skill_id(self, directory: str) -> str:
        base = f"{self.owner}/{self.repo}"
        return f"{base}/{directory}" if directory else base

    async def _search_skill(self, directory: str, tree_sha: str) -> HubSkill:
        skill_md = f"{directory}/SKILL.md" if directory else "SKILL.md"
        content = await self._read_file(skill_md, text=True)
        manifest = content if isinstance(content, str) else ""
        files = {"SKILL.md": manifest}
        return _meta_from_files(
            files,
            fallback_name=directory.rsplit("/", 1)[-1] if directory else self.repo,
            source=self.name,
            trust_level=self.trust_level,
            skill_id=self._skill_id(directory),
            download_url=self._raw_url(skill_md),
            revision=tree_sha,
            raw={"dir": directory, "tree_sha": tree_sha, "repo": f"{self.owner}/{self.repo}"},
        )

    async def search(self, query: str, limit: int = 20) -> list[HubSkill]:
        tree_sha, entries = await self._tree()
        results: list[HubSkill] = []
        for directory in self._skill_dirs(entries):
            skill = await self._search_skill(directory, tree_sha)
            if _matches(skill, query):
                results.append(skill)
        return results[:max(1, limit)]

    def _resolve_directory(self, directories: list[str], skill_id: str) -> str:
        base = f"{self.owner}/{self.repo}"
        if skill_id == base:
            return ""
        if skill_id.startswith(f"{base}/"):
            candidate = skill_id[len(base) + 1:]
            if candidate in directories:
                return candidate
            raise HubNotFound(f"skill id not found in {self.name}: {skill_id}")
        matches = [
            directory for directory in directories
            if directory == skill_id or directory.rsplit("/", 1)[-1] == skill_id
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise HubNotFound(f"skill id not found in {self.name}: {skill_id}")
        raise HubSourceError(f"ambiguous skill id in {self.name}: {skill_id}")

    async def fetch(self, skill_id: str) -> HubBundle:
        try:
            validate_skill_id(skill_id)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        tree_sha, entries = await self._tree()
        directory = self._resolve_directory(self._skill_dirs(entries), skill_id)
        if directory:
            try:
                validate_rel_path(directory)
            except ValueError as exc:
                raise HubSourceError(str(exc)) from exc
        prefix = f"{directory}/" if directory else ""
        members = [entry for entry in entries if entry["path"].startswith(prefix)]
        skill_md_path = f"{prefix}SKILL.md"
        if skill_md_path not in {entry["path"] for entry in members}:
            raise HubNotFound(f"skill directory has no SKILL.md: {skill_id}")
        files: dict[str, str] = {}
        total = 0
        for entry in members:
            if entry["type"] == "tree":
                continue
            if entry["type"] == "symlink" or entry["mode"] == "120000":
                raise HubSourceError(
                    f"GitHub skill bundle contains a symlink: {entry['path']}"
                )
            if entry["type"] != "blob":
                continue
            relative = entry["path"][len(prefix):]
            try:
                validate_rel_path(relative)
            except ValueError as exc:
                raise HubSourceError(str(exc)) from exc
            body = await self._read_file(entry["path"], text=False)
            if not isinstance(body, bytes):
                raise HubSourceError(f"GitHub file could not be read: {entry['path']}")
            if len(body) > MAX_FILE_BYTES:
                raise HubSourceError(f"GitHub file exceeds size limit: {entry['path']}")
            total += len(body)
            if total > MAX_BUNDLE_BYTES:
                raise HubSourceError("GitHub skill bundle exceeds size limit")
            files[relative] = _decode_local_bytes(body)
        files = {relative: files[relative] for relative in sorted(files)}
        skill = _meta_from_files(
            files,
            fallback_name=directory.rsplit("/", 1)[-1] if directory else self.repo,
            source=self.name,
            trust_level=self.trust_level,
            skill_id=self._skill_id(directory),
            download_url=self._raw_url(skill_md_path),
            revision=tree_sha,
            raw={"dir": directory, "tree_sha": tree_sha, "repo": f"{self.owner}/{self.repo}"},
        )
        return HubBundle(skill=skill, files=files)

    async def revisions(self, skill_id: str) -> str | None:
        try:
            validate_skill_id(skill_id)
        except ValueError as exc:
            raise HubSourceError(str(exc)) from exc
        tree_sha, entries = await self._tree()
        self._resolve_directory(self._skill_dirs(entries), skill_id)
        return tree_sha or None
