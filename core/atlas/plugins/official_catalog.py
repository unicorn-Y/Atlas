"""Bundled official plugin seed catalog and reference projection.

ZCode ships a small set of first-party plugins (documents, pdf, presentations,
spreadsheets, image search, browser use, computer use) with a bundled catalog
and an optional CDN refresh. Atlas does not host a plugin CDN, but it does
bundle the same *definitions* so the settings surface can show what a complete
official inventory looks like, which entries are actually installed, and which
required seed paths are missing.

The catalog is intentionally explicit about verification: a local directory
named ``pdf`` is **not** official. Only a plugin source record carrying
``official: true`` is marked verified. Everything else is displayed as a seed
reference with ``verified: false``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "OFFICIAL_PLUGIN_SEEDS",
    "cdn_cache_path",
    "fetch_cdn_manifest",
    "load_cached_cdn_manifest",
    "load_official_cdn_manifest",
    "official_catalog",
    "official_seed_for",
    "parse_cdn_manifest",
    "verify_cdn_manifest_signature",
]

DEFAULT_CDN_REFRESH_HOURS = 6.0
MAX_CDN_MANIFEST_BYTES = 1024 * 1024
CDN_CACHE_FILENAME = "official-cdn-catalog.json"

#: Definitions mirror the first-party ZCode plugin set. ``requiredSeedPaths``
#: are relative to an installed plugin root; the status projection reports
#: which paths are present without exposing plugin file contents.
OFFICIAL_PLUGIN_SEEDS: tuple[dict[str, Any], ...] = (
    {
        "name": "documents",
        "displayName": "Documents",
        "version": "1.0.0",
        "description": "Word documents: create, read, replace and convert DOCX files.",
        "defaultEnabled": True,
        "skills": ["docx", "docx-viewer"],
        "requiredSeedPaths": ["skills/docx/SKILL.md", "skills/docx-viewer/SKILL.md"],
        "mcpServers": [],
        "defaultSource": "bundled",
    },
    {
        "name": "pdf",
        "displayName": "PDF Toolkit",
        "version": "1.0.0",
        "description": "PDF creation, extraction, merge/split and viewer workflows.",
        "defaultEnabled": True,
        "skills": ["pdf", "pdf-viewer"],
        "requiredSeedPaths": ["skills/pdf/SKILL.md", "skills/pdf-viewer/SKILL.md"],
        "mcpServers": [],
        "defaultSource": "bundled",
    },
    {
        "name": "presentations",
        "displayName": "Presentations",
        "version": "1.0.0",
        "description": "PowerPoint authoring and the pptx viewer skill.",
        "defaultEnabled": True,
        "skills": ["pptx", "pptx-viewer"],
        "requiredSeedPaths": ["skills/pptx/SKILL.md", "skills/pptx-viewer/SKILL.md"],
        "mcpServers": [],
        "defaultSource": "bundled",
    },
    {
        "name": "spreadsheets",
        "displayName": "Spreadsheets",
        "version": "1.0.0",
        "description": "Excel workbook authoring and the xlsx viewer skill.",
        "defaultEnabled": True,
        "skills": ["xlsx", "xlsx-viewer"],
        "requiredSeedPaths": ["skills/xlsx/SKILL.md", "skills/xlsx-viewer/SKILL.md"],
        "mcpServers": [],
        "defaultSource": "bundled",
    },
    {
        "name": "image-search",
        "displayName": "Image Search",
        "version": "1.0.0",
        "description": "Official image-search MCP server (hosted; credentials required).",
        "defaultEnabled": False,
        "skills": [],
        "requiredSeedPaths": [".mcp.json"],
        "mcpServers": ["image_search"],
        "defaultSource": "bundled",
    },
    {
        "name": "browser-use",
        "displayName": "Browser Use",
        "version": "1.0.0",
        "description": "Browser automation tools and the browser-use skill.",
        "defaultEnabled": False,
        "skills": ["browser-use"],
        "requiredSeedPaths": ["skills/browser-use/SKILL.md"],
        "mcpServers": [],
        "defaultSource": "bundled",
    },
    {
        "name": "computer-use",
        "displayName": "Computer Use",
        "version": "1.0.0",
        "description": "Desktop computer-use host backed by the node_repl bridge.",
        "defaultEnabled": False,
        "skills": [],
        "requiredSeedPaths": [],
        "mcpServers": ["node_repl"],
        "defaultSource": "bundled",
    },
)

_BY_NAME = {str(item["name"]): item for item in OFFICIAL_PLUGIN_SEEDS}


def official_seed_for(name: str) -> dict[str, Any] | None:
    """Return a copy of one bundled seed definition, if the name is official."""
    seed = _BY_NAME.get(str(name))
    return dict(seed) if seed is not None else None


def _seed_digest(seed: Mapping[str, Any]) -> str:
    payload = json.dumps(seed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _installed_row(seed: Mapping[str, Any], plugin: Mapping[str, Any]) -> dict[str, Any]:
    root = Path(str(plugin.get("path") or ""))
    required = [str(item) for item in seed.get("requiredSeedPaths", []) if isinstance(item, str)]
    present = [item for item in required if root and (root / item).is_file()]
    source = str(plugin.get("source") or "")
    verified = bool(plugin.get("official_attestation")) and bool(plugin.get("official"))
    return {
        "name": seed["name"],
        "displayName": seed.get("displayName", seed["name"]),
        "seedVersion": seed.get("version"),
        "installed": True,
        "installedVersion": str(plugin.get("version") or ""),
        "enabled": bool(plugin.get("enabled", True)),
        "loaded": bool(plugin.get("loaded", False)),
        "source": source,
        "verified": verified,
        "requiredSeedPaths": required,
        "missingSeedPaths": [item for item in required if item not in present],
        "complete": len(present) == len(required),
        "skills": list(seed.get("skills", [])),
        "mcpServers": list(seed.get("mcpServers", [])),
        "defaultEnabled": bool(seed.get("defaultEnabled", True)),
        "seedDigest": _seed_digest(seed),
    }


def _missing_row(seed: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": seed["name"],
        "displayName": seed.get("displayName", seed["name"]),
        "seedVersion": seed.get("version"),
        "installed": False,
        "installedVersion": None,
        "enabled": False,
        "loaded": False,
        "source": str(seed.get("defaultSource") or "bundled"),
        "verified": False,
        "requiredSeedPaths": list(seed.get("requiredSeedPaths", [])),
        "missingSeedPaths": list(seed.get("requiredSeedPaths", [])),
        "complete": False,
        "skills": list(seed.get("skills", [])),
        "mcpServers": list(seed.get("mcpServers", [])),
        "defaultEnabled": bool(seed.get("defaultEnabled", True)),
        "seedDigest": _seed_digest(seed),
    }


def _seed_from_cdn(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate one CDN seed row; never invent version/required paths."""
    name = str(item.get("name") or "").strip().lower()
    if not name or len(name) > 64:
        return None
    if not all(char.isalnum() or char in "-_." for char in name):
        return None
    required = item.get("requiredSeedPaths", [])
    if not isinstance(required, list) or any(
        not isinstance(path, str) or not path or path.startswith(("/", "\\"))
        or ".." in path.replace("\\", "/").split("/")
        for path in required
    ):
        return None
    skills = item.get("skills", [])
    servers = item.get("mcpServers", item.get("mcp_servers", []))
    version = str(item.get("version") or "1.0.0").strip()
    if len(version) > 32:
        return None
    return {
        "name": name,
        "displayName": str(item.get("displayName") or item.get("display_name") or name)[:120],
        "version": version,
        "description": str(item.get("description") or "")[:400],
        "defaultEnabled": bool(item.get("defaultEnabled", item.get("default_enabled", True))),
        "skills": [str(skill)[:100] for skill in skills] if isinstance(skills, list) else [],
        "mcpServers": [str(server)[:100] for server in servers] if isinstance(servers, list) else [],
        "requiredSeedPaths": [str(path) for path in required],
        "defaultSource": "cdn",
    }


def _decode_material(value: str, *, expected_bytes: int | None = None) -> bytes:
    """Decode hex/base64/base64url/PEM material; raise on ambiguity."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty key material")
    if text.startswith("-----BEGIN"):
        import re

        body = re.sub(r"-----[^-]+-----", "", text)
        body = "".join(body.split())
        raw = base64.b64decode(body.encode("ascii"), validate=True)
    elif (
        expected_bytes is not None
        and len(text) == expected_bytes * 2
        and all(char in "0123456789abcdefABCDEF" for char in text)
    ):
        raw = bytes.fromhex(text)
    else:
        try:
            raw = bytes.fromhex(text) if len(text) % 2 == 0 and all(
                char in "0123456789abcdefABCDEF" for char in text
            ) else b""
        except ValueError:
            raw = b""
        if not raw:
            padded = text + "=" * (-len(text) % 4)
            try:
                raw = base64.b64decode(padded.encode("ascii"), validate=True)
            except (binascii.Error, ValueError):
                raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    if expected_bytes is not None and len(raw) != expected_bytes:
        raise ValueError(f"key material must be {expected_bytes} bytes")
    return raw


def _canonical_signing_payload(payload: Mapping[str, Any]) -> bytes:
    """The detached-signature payload: canonical JSON without ``signature``."""
    unsigned = {key: value for key, value in payload.items() if key != "signature"}
    return json.dumps(
        unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def verify_cdn_manifest_signature(payload: Any, public_key: str) -> bool:
    """Verify a detached Ed25519 signature over the canonical manifest.

    The signature covers the manifest minus its own ``signature`` field. Hex,
    base64 and PEM public keys are accepted. Any malformed input, missing
    signature or crypto error returns ``False`` (fail closed); this function
    never raises into a request handler.
    """
    if not isinstance(payload, Mapping):
        return False
    signature = payload.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        key_bytes = _decode_material(public_key, expected_bytes=32)
        signature_bytes = _decode_material(signature, expected_bytes=64)
        Ed25519PublicKey.from_public_bytes(key_bytes).verify(
            signature_bytes, _canonical_signing_payload(payload),
        )
        return True
    except Exception:  # noqa: BLE001 — verification failures are a boolean, never an exception
        return False


def parse_cdn_manifest(
    payload: Any,
    *,
    expected_origin: str | None = None,
    public_key: str | None = None,
) -> dict[str, Any]:
    """Parse one CDN catalog document without trusting it.

    The manifest is rejected unless it is a version-1 document with a list of
    seeds. A ``signature``/``attestation`` field is preserved so a later
    verifier can promote rows; parsing alone never marks a plugin official.
    Non-https ``cdnUrl`` or an origin mismatch fails closed. When *public_key*
    is supplied the detached Ed25519 signature is required and verified, or the
    document is rejected.
    """

    if not isinstance(payload, Mapping):
        raise ValueError("CDN 清单必须是 JSON 对象")
    if payload.get("format") != "atlas-official-plugin-catalog":
        raise ValueError("CDN 清单格式不受支持")
    if payload.get("version") != 1:
        raise ValueError("CDN 清单版本不受支持")
    cdn_url = str(payload.get("cdnUrl") or payload.get("cdn_url") or "").strip()
    if cdn_url:
        from urllib.parse import urlsplit

        parsed = urlsplit(cdn_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("CDN 地址必须是 https URL")
        if expected_origin:
            origin = f"{parsed.scheme}://{parsed.netloc}".casefold()
            if origin != expected_origin.strip().casefold():
                raise ValueError("CDN 清单来源与配置不一致")
    raw_seeds = payload.get("seeds", payload.get("plugins"))
    if not isinstance(raw_seeds, list) or not raw_seeds:
        raise ValueError("CDN 清单没有插件种子")
    seeds: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_seeds:
        if not isinstance(item, Mapping):
            continue
        seed = _seed_from_cdn(item)
        if seed is None or seed["name"] in seen:
            continue
        seen.add(seed["name"])
        seeds.append(seed)
    if not seeds:
        raise ValueError("CDN 清单没有有效插件种子")
    verified = verify_cdn_manifest_signature(payload, public_key) if public_key else False
    if public_key and not verified:
        raise ValueError("CDN 清单签名验证失败")
    return {
        "format": "atlas-official-plugin-cdn",
        "version": 1,
        "cdnUrl": cdn_url,
        "attestation": payload.get("attestation") if isinstance(payload.get("attestation"), str) else None,
        "signature": payload.get("signature") if isinstance(payload.get("signature"), str) else None,
        "verified": bool(verified),
        "seeds": seeds,
    }


def _iso_timestamp(value: float) -> str:
    try:
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    except (OSError, OverflowError, ValueError, TypeError):
        return ""


def cdn_cache_path() -> Path:
    """Where the last verified CDN manifest is cached for offline starts."""
    override = os.environ.get("ATLAS_OFFICIAL_CDN_CACHE", "").strip()
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override))).resolve()
    try:
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT) / "plugins" / CDN_CACHE_FILENAME
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
        return Path.home() / ".atlas" / "plugins" / CDN_CACHE_FILENAME


def _write_cache(payload: Mapping[str, Any], *, source_url: str, path: Path | None = None) -> Path:
    target = path or cdn_cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "fetched_at": time.time(),
        "source_url": source_url,
        "payload": dict(payload),
    }
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, sort_keys=True), encoding="utf-8",
    )
    os.replace(temporary, target)
    return target


def load_cached_cdn_manifest(
    *,
    path: Path | None = None,
    public_key: str | None = None,
    expected_origin: str | None = None,
) -> dict[str, Any] | None:
    """Parse the cached manifest; a corrupt/unsigned cache returns ``None``."""
    target = path or cdn_cache_path()
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(document, Mapping) or not isinstance(document.get("payload"), Mapping):
        return None
    try:
        manifest = parse_cdn_manifest(
            document["payload"], expected_origin=expected_origin, public_key=public_key,
        )
    except (ValueError, TypeError):
        return None
    fetched_at = document.get("fetched_at")
    if not isinstance(fetched_at, (int, float)):
        return None
    return {
        "manifest": manifest,
        "fetched_at": float(fetched_at),
        "source_url": str(document.get("source_url") or ""),
    }


async def fetch_cdn_manifest(
    url: str,
    *,
    public_key: str,
    expected_origin: str | None = None,
    client: Any = None,
    timeout: float = 8.0,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch, verify and cache one remote official catalog.

    The remote document is only accepted when *public_key* verifies its
    signature; an unsigned document, a bad signature or a non-https URL raises
    ``ValueError`` and leaves the bundled seed as the caller's fallback. Serialized
    bytes are capped at :data:`MAX_CDN_MANIFEST_BYTES` before JSON parsing.
    """
    from urllib.parse import urlsplit

    target_url = str(url or "").strip()
    parsed = urlsplit(target_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("官方 CDN 地址必须是 https URL")
    if not str(public_key or "").strip():
        raise ValueError("远程官方 CDN 清单必须配置签名公钥")

    async def _load(http: Any) -> dict[str, Any]:
        response = await http.get(target_url)
        response.raise_for_status()
        raw = response.content
        if len(raw) > MAX_CDN_MANIFEST_BYTES:
            raise ValueError("官方 CDN 清单超过大小上限")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("官方 CDN 清单不是合法 JSON") from exc
        manifest = parse_cdn_manifest(
            payload, expected_origin=expected_origin or f"{parsed.scheme}://{parsed.netloc}",
            public_key=public_key,
        )
        _write_cache(payload, source_url=target_url, path=cache_path)
        return {
            **manifest,
            "cdnSource": "remote",
            "fetchedAt": datetime.now(UTC).isoformat(),
        }

    if client is not None:
        return await _load(client)
    import httpx

    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False,
    ) as http:
        return await _load(http)


async def load_official_cdn_manifest(
    config: Any,
    *,
    client: Any = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve the official catalog source: fresh cache, remote, or bundled.

    Returns ``{"manifest": dict|None, "source": "cache"|"remote"|"bundled",
    "error": str|None, "stale": bool}``. Any network/verification failure falls
    back to a previously verified cache when one exists, then to the bundled
    seed. The route never raises because of the CDN.
    """
    url = str(config.get("plugins.official.cdn_url", "") or "") if config is not None else ""
    public_key = str(
        config.get("plugins.official.cdn_public_key", "") or ""
    ) if config is not None else ""
    try:
        refresh_hours = float(
            config.get("plugins.official.cdn_refresh_hours", DEFAULT_CDN_REFRESH_HOURS)
            if config is not None else DEFAULT_CDN_REFRESH_HOURS
        )
    except (TypeError, ValueError):
        refresh_hours = DEFAULT_CDN_REFRESH_HOURS
    if not url:
        return {"manifest": None, "source": "bundled", "error": None, "stale": False}
    if not public_key.strip():
        return {
            "manifest": None,
            "source": "bundled",
            "error": "官方 CDN 未配置签名公钥；已回退内置清单。",
            "stale": False,
        }
    cached = load_cached_cdn_manifest(path=cache_path, public_key=public_key)
    now = time.time()
    if cached is not None and now - cached["fetched_at"] < max(refresh_hours, 0.01) * 3600:
        return {
            "manifest": cached["manifest"],
            "source": "cache",
            "error": None,
            "stale": False,
            "fetchedAt": _iso_timestamp(cached["fetched_at"]),
        }
    try:
        manifest = await fetch_cdn_manifest(
            url, public_key=public_key, client=client, cache_path=cache_path,
        )
        return {"manifest": manifest, "source": "remote", "error": None, "stale": False}
    except Exception as exc:  # noqa: BLE001 — a CDN failure must fall back, never 500 the route
        if cached is not None:
            return {
                "manifest": cached["manifest"],
                "source": "cache",
                "error": f"官方 CDN 刷新失败：{exc}",
                "stale": True,
                "fetchedAt": _iso_timestamp(cached["fetched_at"]),
            }
        return {
            "manifest": None,
            "source": "bundled",
            "error": f"官方 CDN 拉取失败：{exc}",
            "stale": False,
        }


def _merge_seeds(
    bundled: tuple[dict[str, Any], ...],
    cdn: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """CDN rows override a same-name bundled seed's metadata, never its trust."""
    merged = [dict(seed) for seed in bundled]
    if not isinstance(cdn, Mapping):
        return merged
    rows = cdn.get("seeds")
    if not isinstance(rows, list):
        return merged
    by_name = {seed["name"]: index for index, seed in enumerate(merged)}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "")
        if not name:
            continue
        entry = {
            **dict(row),
            # A CDN row stays a seed reference. Only an installed plugin with an
            # attestation can render as verified in the status projection.
            "defaultSource": "cdn",
        }
        if name in by_name:
            merged[by_name[name]] = {**merged[by_name[name]], **entry}
        else:
            merged.append(entry)
            by_name[name] = len(merged) - 1
    return merged


def official_catalog(
    runtime: Any = None,
    *,
    cdn_url: str | None = None,
    cdn_manifest: Mapping[str, Any] | None = None,
    cdn_source: str = "",
    cdn_error: str | None = None,
) -> dict[str, Any]:
    """Merge the bundled seed with an optional CDN manifest and installed state.

    ``cdn_manifest`` must already have passed :func:`parse_cdn_manifest` (and,
    for a remote document, its signature check); this function never fetches a
    remote document so the settings route stays usable offline. A CDN row
    changes the displayed seed but does not claim official status for a local
    install. ``cdn_source``/``cdn_error`` report cache-vs-remote and the reason a
    fallback to the bundled seed happened.
    """

    plugins: list[dict[str, Any]] = []
    installed_by_name: dict[str, Mapping[str, Any]] = {}
    if runtime is not None:
        try:
            for plugin in runtime.discover():
                if isinstance(plugin, Mapping) and plugin.get("name"):
                    installed_by_name[str(plugin["name"])] = plugin
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            installed_by_name = {}
    seeds = _merge_seeds(OFFICIAL_PLUGIN_SEEDS, cdn_manifest)
    for seed in seeds:
        installed = installed_by_name.get(str(seed["name"]))
        plugins.append(_installed_row(seed, installed) if installed else _missing_row(seed))
    return {
        "format": "atlas-official-plugin-catalog",
        "version": 1,
        "generatedAt": datetime.now(UTC).isoformat(),
        "cdnUrl": cdn_url or str((cdn_manifest or {}).get("cdnUrl") or ""),
        "cdnApplied": bool(cdn_manifest),
        "cdnVerified": bool((cdn_manifest or {}).get("verified")),
        "cdnSource": str(cdn_source or ("cdn" if cdn_manifest else "bundled")),
        "cdnError": cdn_error,
        "seeds": [dict(item) for item in seeds],
        "plugins": plugins,
        "counts": {
            "seeds": len(seeds),
            "installed": sum(1 for item in plugins if item["installed"]),
            "complete": sum(1 for item in plugins if item["complete"]),
            "cdnSeeds": sum(1 for item in seeds if item.get("defaultSource") == "cdn"),
        },
    }
