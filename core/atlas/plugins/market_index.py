"""DSH plugin market index (format 1) and Claude marketplace validation.

DSH defines one installable catalog format in
``packages/util/plugin-market-index/src/index.ts``: a strict, versioned index
(``format: 1``) with localized text, declared categories/labels/sort keys,
exactly one source per version, and versions ordered by descending SemVer.
Claude/Atlas marketplaces instead ship ``marketplace.json`` with a looser
``plugins`` array. Atlas historically read the latter without validating it,
so a malformed catalog surfaced as a failed install much later, and the index
had no notion of a trusted source.

This module keeps the runtime honest without copying DSH's implementation:

* :func:`parse_market_index` validates format 1 (first violation carries its
  JSON path, like ``MarketIndexError``) and returns a normalized catalog;
* :func:`parse_marketplace_document` validates the Claude shape Atlas already
  installs from;
* :func:`marketplace_rows` merges both, so ``list_marketplace_plugins`` reports
  one stable row per plugin regardless of which format the market used;
* :func:`market_install_target` builds the pinned install spec for one version
  (npm ``name@version`` or ``git+https://...#commit``), matching DSH.

Everything here is pure: paths are read by the caller, no network access and no
command execution happen in this module.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

#: File names a marketplace root may carry.
MARKET_INDEX_NAMES = ("index.json",)
MARKETPLACE_NAMES = (".claude-plugin/marketplace.json", "marketplace.json")

#: Reports which catalog/trust state a marketplace record is in.
FORMAT_DSH = "dsh-market-index-1"
FORMAT_CLAUDE = "claude-marketplace"
FORMAT_NONE = "none"

_LANGUAGE_ID = re.compile(r"^[a-z]{2,8}(?:-[a-z0-9]{1,8})*$")
_PACKAGE_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
_PACKAGE_NAME_MAX_LENGTH = 214
_NUMERIC = r"(?:0|[1-9]\d*)"
_SEMVER = re.compile(
    rf"^{_NUMERIC}\.{_NUMERIC}\.{_NUMERIC}"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._@+-]+$")
_MAX_TIMESTAMP = 10**11
#: npm range syntax node-semver accepts for ``engines.dsh``. A full parser is
#: node-semver's job; this refuses values DSH would refuse (empty, control
#: characters, workspace protocol) without pretending to validate the grammar.
_RANGE_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f]")


class MarketIndexError(ValueError):
    """One violated rule in a market document, with its JSON path."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"{path} {reason}")
        self.path = path
        self.reason = reason
        self.name = "MarketIndexError"

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason, "message": str(self)}


def _fail(path: str, reason: str) -> None:
    raise MarketIndexError(path, reason)


def _object(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(path, "must be an object")
    return value


def _string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(path, "must be a string with a non-whitespace character")
    return value


def _optional(obj: dict[str, Any], key: str, path: str, read: Any) -> Any:
    if key not in obj or obj[key] is None:
        return None
    return read(obj[key], f"{path}.{key}")


def _localized(value: Any, path: str) -> Any:
    if isinstance(value, str):
        return _string(value, path)
    obj = _object(value, path)
    text: dict[str, str] = {}
    for language, member in obj.items():
        if not _LANGUAGE_ID.fullmatch(str(language)):
            _fail(f"{path}.{language}", "must be keyed by a lowercase language id")
        text[str(language)] = _string(member, f"{path}.{language}")
    if "en" not in text:
        _fail(path, "must contain en")
    return text


def _semver_key(version: str) -> tuple[Any, ...]:
    """Comparable SemVer precedence key (build metadata dropped)."""
    core, _, build = version.partition("+")
    release, _, prerelease = core.partition("-")
    parts = release.split(".")
    if prerelease == "":
        return (int(parts[0]), int(parts[1]), int(parts[2]), 1)
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease.split(".")
    )
    return (int(parts[0]), int(parts[1]), int(parts[2]), 0, identifiers)


def _http_url(value: Any, path: str, protocols: tuple[str, ...]) -> str:
    text = _string(value, path)
    schemes = tuple(item.rstrip(":") for item in protocols)
    try:
        parsed = urlsplit(text)
    except ValueError:
        _fail(path, "must be an absolute URL")
    if parsed.scheme not in schemes or not parsed.netloc:
        _fail(path, f"must use {' or '.join(schemes)}")
    if parsed.username is not None or parsed.password is not None:
        _fail(path, "must not contain credentials")
    if "?" in text or "#" in text:
        _fail(path, "must not contain a query or fragment")
    return text


def _package_path(value: Any, path: str) -> str:
    text = _string(value, path)
    if any(part in {"", ".", ".."} or not _PATH_SEGMENT.fullmatch(part)
           for part in text.split("/")):
        _fail(path, "must be a relative directory of letters, digits, and ._@+- segments without . or ..")
    return text


def _declarations(value: Any, path: str, read: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for declared_id, member in _object(value, path).items():
        if declared_id == "":
            _fail(path, "must not declare an empty id")
        result[str(declared_id)] = read(_object(member, f"{path}.{declared_id}"), f"{path}.{declared_id}")
    return result


def _declared_id(value: Any, path: str, declared: dict[str, Any]) -> str:
    declared_id = _string(value, path)
    if declared_id not in declared:
        _fail(path, f'references undeclared id "{declared_id}"')
    return declared_id


def _metadata(value: Any, path: str) -> dict[str, Any]:
    obj = {} if value is None else _object(value, path)
    categories = _optional(obj, "categories", path, lambda member, at: _declarations(
        member, at, lambda item, item_at: {"title": _localized(item.get("title"), f"{item_at}.title")},
    )) or {}
    labels = _optional(obj, "labels", path, lambda member, at: _declarations(
        member, at, lambda item, item_at: {"title": _localized(item.get("title"), f"{item_at}.title")},
    )) or {}
    sort_keys = _optional(obj, "sortKeys", path, lambda member, at: _declarations(
        member, at, lambda item, item_at: _sort_key_declaration(item, item_at),
    )) or {}
    return {"categories": categories, "labels": labels, "sortKeys": sort_keys}


def _sort_key_declaration(item: dict[str, Any], path: str) -> dict[str, Any]:
    order = item.get("order")
    if order not in {"asc", "desc"}:
        _fail(f"{path}.order", 'must be "asc" or "desc"')
    return {"title": _localized(item.get("title"), f"{path}.title"), "order": order}


def _plugin_metadata(value: Any, path: str, index_metadata: dict[str, Any]) -> dict[str, Any]:
    obj = {} if value is None else _object(value, path)
    result: dict[str, Any] = {"keywords": [], "labels": [], "sortKeys": {}}
    if obj.get("category") is not None:
        result["category"] = _declared_id(obj["category"], f"{path}.category", index_metadata["categories"])
    keywords = obj.get("keywords")
    if keywords is not None:
        if not isinstance(keywords, list) or any(not isinstance(item, str) for item in keywords):
            _fail(f"{path}.keywords", "must be an array of strings")
        result["keywords"] = list(keywords)
    labels = obj.get("labels")
    if labels is not None:
        if not isinstance(labels, list):
            _fail(f"{path}.labels", "must be an array")
        resolved = [
            _declared_id(item, f"{path}.labels[{position}]", index_metadata["labels"])
            for position, item in enumerate(labels)
        ]
        if len(set(resolved)) != len(resolved):
            _fail(f"{path}.labels", "must not repeat a label")
        result["labels"] = resolved
    sort_keys = obj.get("sortKeys")
    if sort_keys is not None:
        values: dict[str, float] = {}
        for key, member in _object(sort_keys, f"{path}.sortKeys").items():
            _declared_id(key, f"{path}.sortKeys.{key}", index_metadata["sortKeys"])
            if member is None:
                continue
            if not isinstance(member, (int, float)) or isinstance(member, bool):
                _fail(f"{path}.sortKeys.{key}", "must be a finite number")
            values[str(key)] = float(member)
        result["sortKeys"] = values
    return result


def _source(value: Any, path: str) -> dict[str, Any]:
    obj = _object(value, path)
    kind = obj.get("type")
    if kind == "npm":
        registry = _optional(obj, "registry", path, lambda member, at: _http_url(member, at, ("https:", "http:")))
        return {"type": "npm", **({"registry": registry} if registry else {})}
    if kind == "git":
        url = _http_url(obj.get("url"), f"{path}.url", ("https:",))
        if urlsplit(url).path.count("/") < 2:
            _fail(f"{path}.url", "must name a repository with at least two path segments")
        commit = _string(obj.get("commit"), f"{path}.commit")
        if not _COMMIT.fullmatch(commit):
            _fail(f"{path}.commit", "must be a lowercase 40-hex-digit commit SHA")
        directory = _optional(obj, "path", path, _package_path)
        return {
            "type": "git", "url": url, "commit": commit,
            **({"path": directory} if directory else {}),
        }
    _fail(f"{path}.type", 'must be "npm" or "git"')


def _engines(value: Any, path: str) -> dict[str, Any]:
    obj = {} if value is None else _object(value, path)
    dsh = _string(obj["dsh"], f"{path}.dsh") if obj.get("dsh") is not None else None
    if dsh is not None:
        if dsh.startswith("workspace:") or not dsh.strip() or _RANGE_FORBIDDEN.search(dsh):
            _fail(f"{path}.dsh", "must be a SemVer range")
    return {"dsh": dsh} if dsh else {}


def _icon(value: Any, path: str, index_url: str) -> str:
    text = _string(value, path)
    if text.startswith("data:"):
        if not re.fullmatch(r"data:(?:image/svg\+xml|image/png|image/jpeg|image/webp);base64,[A-Za-z0-9+/]*={0,2}", text):
            _fail(path, "must be a base64 SVG, PNG, JPEG, or WebP data URL")
        return text
    parsed_index = urlsplit(index_url)
    reference = urlsplit(text)
    if parsed_index.scheme == "https" and not reference.scheme and not reference.netloc:
        # DSH resolves a relative icon against the index URL and requires the
        # result to stay on https. Traversal cannot escape an absolute URL that
        # the browser/consumer resolves with standard URL rules, so urljoin is
        # the faithful operation here.
        if any(part == ".." for part in text.split("/")):
            _fail(path, "must not traverse above the index location")
        resolved = urljoin(index_url, text)
        _http_url(resolved, path, ("https:", "http:"))
        return resolved
    if parsed_index.scheme == "file" and not reference.scheme and not reference.netloc:
        if any(part == ".." for part in text.split("/")):
            _fail(path, "must not traverse above the index location")
        return text
    _http_url(text, path, ("https:", "http:"))
    return text


def _version(value: Any, path: str) -> dict[str, Any]:
    obj = _object(value, path)
    version = _string(obj.get("version"), f"{path}.version")
    if not _SEMVER.fullmatch(version):
        _fail(f"{path}.version", "must be an exact SemVer version")
    timestamp = obj.get("publishTimestamp")
    if (not isinstance(timestamp, int) or isinstance(timestamp, bool)
            or timestamp < 0 or timestamp >= _MAX_TIMESTAMP):
        _fail(f"{path}.publishTimestamp", "must be an integer number of Unix seconds in [0, 10^11)")
    return {
        "version": version,
        "publishTimestamp": timestamp,
        "source": _source(obj.get("source"), f"{path}.source"),
        "engines": _engines(obj.get("engines"), f"{path}.engines"),
    }


def _versions(value: Any, path: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        _fail(path, "must be a non-empty array")
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for position, member in enumerate(value):
        at = f"{path}[{position}]"
        entry = _version(member, at)
        if entry["version"] in seen:
            _fail(f"{at}.version", f'duplicates {entry["version"]}')
        seen.add(entry["version"])
        parsed.append(entry)
    return sorted(parsed, key=lambda item: _semver_key(item["version"]), reverse=True)


def _plugin(value: Any, path: str, index_metadata: dict[str, Any], index_url: str) -> dict[str, Any]:
    obj = _object(value, path)
    name = _string(obj.get("name"), f"{path}.name")
    if len(name) > _PACKAGE_NAME_MAX_LENGTH or not _PACKAGE_NAME.fullmatch(name):
        _fail(f"{path}.name", "must be a valid npm package name")
    result: dict[str, Any] = {"name": name}
    for field, reader in (
        ("title", _localized), ("description", _localized),
    ):
        if obj.get(field) is not None:
            result[field] = reader(obj[field], f"{path}.{field}")
    if obj.get("icon") is not None:
        result["icon"] = _icon(obj["icon"], f"{path}.icon", index_url)
    for field in ("author",):
        if obj.get(field) is not None:
            result[field] = _string(obj[field], f"{path}.{field}")
    if obj.get("homepage") is not None:
        result["homepage"] = _http_url(obj["homepage"], f"{path}.homepage", ("https:", "http:"))
    if obj.get("repository") is not None:
        repository = _object(obj["repository"], f"{path}.repository")
        directory = _optional(repository, "directory", f"{path}.repository", _package_path)
        result["repository"] = {
            "url": _http_url(repository.get("url"), f"{path}.repository.url", ("https:", "http:")),
            **({"directory": directory} if directory else {}),
        }
    result["metadata"] = _plugin_metadata(obj.get("metadata"), f"{path}.metadata", index_metadata)
    result["versions"] = _versions(obj.get("versions"), f"{path}.versions")
    return result


def parse_market_index(value: Any, index_url: str) -> dict[str, Any]:
    """Validate a format-1 catalog and return its normalized form.

    Raises :class:`MarketIndexError` with the offending JSON path.
    """
    if not isinstance(index_url, str) or not index_url.strip():
        _fail("$", "index URL must be an absolute URL")
    parsed_index = urlsplit(index_url)
    if not parsed_index.scheme or (parsed_index.scheme != "file" and not parsed_index.netloc):
        _fail("$", f'index URL "{index_url}" must be an absolute URL')
    obj = _object(value, "$")
    if obj.get("format") != 1:
        _fail("$.format", "must be 1")
    metadata = _metadata(obj.get("metadata"), "$.metadata")
    if not isinstance(obj.get("plugins"), list):
        _fail("$.plugins", "must be an array")
    names: set[str] = set()
    plugins: list[dict[str, Any]] = []
    for position, member in enumerate(obj["plugins"]):
        at = f"$.plugins[{position}]"
        plugin = _plugin(member, at, metadata, index_url)
        if plugin["name"] in names:
            _fail(f"{at}.name", f'duplicates {plugin["name"]}')
        names.add(plugin["name"])
        plugins.append(plugin)
    result: dict[str, Any] = {
        "format": 1,
        "title": _localized(obj.get("title"), "$.title"),
        "metadata": metadata,
        "plugins": plugins,
    }
    if obj.get("description") is not None:
        result["description"] = _localized(obj["description"], "$.description")
    return result


def parse_marketplace_document(value: Any) -> dict[str, Any]:
    """Validate a Claude/Atlas ``marketplace.json`` document.

    Atlas has always accepted this looser shape; the validation is therefore
    limited to what an install actually needs — a ``plugins`` array of objects
    with a usable ``name`` — and reports per-entry problems as warnings rather
    than refusing an otherwise usable catalog.
    """
    obj = _object(value, "$")
    diagnostics: list[dict[str, str]] = []
    if "name" in obj and not isinstance(obj["name"], str):
        diagnostics.append({"severity": "error", "path": "$.name", "message": "name must be a string"})
    plugins = obj.get("plugins")
    if not isinstance(plugins, list):
        _fail("$.plugins", "must be an array")
    seen: set[str] = set()
    for position, entry in enumerate(plugins):
        at = f"$.plugins[{position}]"
        if not isinstance(entry, dict):
            diagnostics.append({"severity": "error", "path": at, "message": "must be an object"})
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            diagnostics.append({"severity": "error", "path": f"{at}.name", "message": "must name the plugin"})
            continue
        if name in seen:
            diagnostics.append({"severity": "error", "path": f"{at}.name", "message": f'duplicates {name}'})
        seen.add(name)
        source = entry.get("source")
        if source is not None and not isinstance(source, (str, dict)):
            diagnostics.append({"severity": "error", "path": f"{at}.source", "message": "must be a string or object"})
        if entry.get("version") is not None and not isinstance(entry["version"], str):
            diagnostics.append({"severity": "error", "path": f"{at}.version", "message": "must be a string"})
    errors = sum(item["severity"] == "error" for item in diagnostics)
    return {
        "format": FORMAT_CLAUDE,
        "name": obj.get("name") if isinstance(obj.get("name"), str) else "",
        "plugins": plugins,
        "diagnostics": diagnostics,
        "valid": errors == 0,
    }


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object; a missing/unparseable file reports ``{}``."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_marketplace_documents(root: Path) -> dict[str, Any]:
    """Read both catalog formats a marketplace root may carry.

    Returns ``{"dsH": parsed|None, "claude": parsed|None, "diagnostics": [...]}``.
    A malformed DSH index is an error the caller must surface (it declares
    installable versions); a malformed Claude catalog is reported per entry.
    """
    root = Path(root)
    diagnostics: list[dict[str, str]] = []
    dsh_index: dict[str, Any] | None = None
    claude: dict[str, Any] | None = None
    index_path = next((root / name for name in MARKET_INDEX_NAMES if (root / name).is_file()), None)
    if index_path is not None:
        raw = read_json(index_path)
        try:
            dsh_index = parse_market_index(raw, index_path.resolve().as_uri())
        except MarketIndexError as exc:
            diagnostics.append({"severity": "error", **exc.to_dict()})
    manifest_path = next((root / name for name in MARKETPLACE_NAMES if (root / name).is_file()), None)
    if manifest_path is not None:
        raw = read_json(manifest_path)
        try:
            claude = parse_marketplace_document(raw)
        except MarketIndexError as exc:
            diagnostics.append({"severity": "error", **exc.to_dict()})
        else:
            diagnostics.extend(
                {**item, "severity": item.get("severity", "error")}
                for item in claude["diagnostics"]
            )
    return {"dshIndex": dsh_index, "claude": claude, "diagnostics": diagnostics}


def market_install_target(name: str, version: dict[str, Any]) -> dict[str, str]:
    """Pinned install arguments for one index version (DSH parity)."""
    source = version.get("source") if isinstance(version, dict) else None
    if not isinstance(source, dict):
        raise ValueError("market version has no source")
    version_text = str(version.get("version") or "")
    if source.get("type") == "npm":
        target = {"spec": f"{name}@{version_text}"}
        if isinstance(source.get("registry"), str) and source["registry"]:
            target["registry"] = source["registry"]
        return target
    if source.get("type") == "git":
        repository = str(source.get("url") or "")
        if not repository.endswith(".git"):
            repository = f"{repository}.git"
        spec = f"git+{repository}#{source.get('commit')}"
        if source.get("path"):
            spec = f"{spec}&path:/{source['path']}"
        return {"spec": spec}
    raise ValueError("unsupported market source type")


def _row_from_dsh(plugin: dict[str, Any], marketplace: str, trusted: bool) -> dict[str, Any]:
    latest = plugin["versions"][0]
    row: dict[str, Any] = {
        "name": plugin["name"],
        "version": latest["version"],
        "versions": [item["version"] for item in plugin["versions"]],
        "source": latest["source"],
        "marketplace": marketplace,
        "indexFormat": FORMAT_DSH,
        "trusted": trusted,
        "installTarget": market_install_target(plugin["name"], latest),
        # Atlas' marketplace install route resolves Claude-style entries; a
        # format-1 row is listed with its pinned target and installed through
        # the governed npm/git operation, so this route must not pretend to
        # apply it (that would ignore the pin).
        "installable": False,
        "installReason": "DSH format-1 entry: install through the governed npm/git route with the pinned target",
        "metadata": plugin.get("metadata", {}),
    }
    for field in ("title", "description", "author", "homepage", "repository", "icon"):
        if field in plugin:
            row[field] = plugin[field]
    return row


def marketplace_rows(
    documents: dict[str, Any], marketplace: str, *, trusted: bool,
) -> list[dict[str, Any]]:
    """Merge both catalog formats into stable listing rows, one per name.

    A Claude entry wins over an index entry of the same name because it is the
    catalog Atlas resolves installs from; the index contributes versions and
    pins for entries the marketplace document does not list.
    """
    rows: dict[str, dict[str, Any]] = {}
    claude = documents.get("claude")
    if isinstance(claude, dict):
        for entry in claude.get("plugins") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            rows.setdefault(entry["name"], dict(
                entry, marketplace=marketplace, indexFormat=FORMAT_CLAUDE,
                trusted=trusted, installable=True,
            ))
    dsh_index = documents.get("dshIndex")
    if isinstance(dsh_index, dict):
        for plugin in dsh_index.get("plugins") or []:
            name = plugin["name"]
            row = _row_from_dsh(plugin, marketplace, trusted)
            if name in rows:
                rows[name].update({
                    "versions": row["versions"],
                    "latestVersion": row["version"],
                    "installTarget": row["installTarget"],
                    "indexFormat": f"{rows[name].get('indexFormat')}+{FORMAT_DSH}",
                })
            else:
                rows[name] = row
    return [rows[name] for name in sorted(rows)]