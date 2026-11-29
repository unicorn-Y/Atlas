"""Bundled, offline visualisation runtime assets.

The visualize skill ships pinned browser builds of D3, Floating UI and Lucide
next to its CSS, inner kit and standalone shell.  Those bytes are the fallback
for fragments that name a public CDN: the sandbox rewrites the ``src`` to a
``data:`` URL and a standalone export pairs the shell with the same local
bytes, so opening either surface never depends on the network.

Hash verification is deliberate.  A vendor directory is data, not code the
host authored, and serving a modified file would silently change the meaning
of "pinned version".
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any

_ASSET_TAIL = Path("skills") / "creative" / "visualize" / "assets"
_VENDOR_URL_RE = re.compile(r"""(?is)<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["'][^>]*>""")
_SAFE_ASSET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CALENDAR_TAG_RE = re.compile(r"\bviz-calendar\b", re.IGNORECASE)
_FRAGMENT_PLACEHOLDER = "<!--__INLINE_VISUALIZATION_FRAGMENT__-->"


class VisualizeAssetError(ValueError):
    """A bundled asset is missing or no longer matches its recorded hash."""


def _candidate_roots() -> list[Path]:
    here = Path(__file__).resolve()
    roots: list[Path] = []
    # core/atlas/genui/assets.py -> repository root is parents[3]
    repository = here.parents[3]
    roots.append(repository)
    # A packaged install may place skills beside the atlas package.
    roots.append(here.parents[2])
    import os

    configured = os.environ.get("ATLAS_VISUALIZE_ASSETS", "").strip()
    if configured:
        roots.insert(0, Path(configured).expanduser())
    return roots


def asset_root() -> Path | None:
    """Return the directory holding the visualize skill assets, if bundled."""

    for root in _candidate_roots():
        candidate = root if root.name == "assets" else root / _ASSET_TAIL
        if (candidate / "runtime-manifest.json").is_file() and (candidate / "vendor" / "manifest.json").is_file():
            return candidate
    return None


def assets_available() -> bool:
    return asset_root() is not None


@lru_cache(maxsize=1)
def vendor_manifest() -> dict[str, Any]:
    """The verified vendor manifest, keyed by the upstream URL."""

    root = asset_root()
    if root is None:
        return {"version": 1, "resources": []}
    manifest = json.loads((root / "vendor" / "manifest.json").read_text(encoding="utf-8"))
    resources = manifest.get("resources")
    if not isinstance(resources, list):
        raise VisualizeAssetError("vendor manifest has no resources list")
    seen: set[str] = set()
    for entry in resources:
        if not isinstance(entry, dict):
            raise VisualizeAssetError("vendor manifest entry must be an object")
        url, file = str(entry.get("url") or ""), str(entry.get("file") or "")
        if not url or url in seen:
            raise VisualizeAssetError("vendor manifest has a duplicate or empty URL")
        if not _SAFE_ASSET_RE.match(file):
            raise VisualizeAssetError(f"invalid bundled resource path: {file}")
        seen.add(url)
    return manifest


def vendor_resources() -> dict[str, dict[str, Any]]:
    return {str(entry["url"]): entry for entry in vendor_manifest()["resources"]}


def _verified_bytes(entry: dict[str, Any]) -> bytes:
    root = asset_root()
    if root is None:
        raise VisualizeAssetError("visualize assets are not bundled")
    file = str(entry["file"])
    path = (root / "vendor" / file).resolve()
    if path.parent != (root / "vendor").resolve() or not path.is_file():
        raise VisualizeAssetError(f"missing bundled resource: {file}")
    data = path.read_bytes()
    expected = str(entry.get("sha256") or "")
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise VisualizeAssetError(f"bundled resource hash mismatch: {file}")
    return data


def vendor_data_url(entry: dict[str, Any]) -> str:
    encoded = base64.b64encode(_verified_bytes(entry)).decode("ascii")
    return "data:text/javascript;base64," + encoded


def localize_vendor_scripts(html: str) -> tuple[str, list[str]]:
    """Rewrite known CDN ``<script src>`` tags to local data URLs.

    Unknown scripts and styles are untouched; the sandbox CSP still bounds
    them.  Returns the document and the list of URLs that were localized.
    """

    resources = vendor_resources()
    if not resources:
        return html, []
    replaced: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        url = match.group(1)
        entry = resources.get(url)
        if entry is None:
            return match.group(0)
        try:
            data_url = vendor_data_url(entry)
        except VisualizeAssetError:
            return match.group(0)
        tag = match.group(0)
        rewritten = re.sub(
            r"""(?is)(\bsrc\s*=\s*["'])%s(["'])""" % re.escape(url),
            lambda item: item.group(1) + data_url + item.group(2),
            tag,
            count=1,
        )
        replaced.append(url)
        return rewritten

    return _VENDOR_URL_RE.sub(_replace, html), replaced


def embed_vendor_scripts(html: str) -> str:
    """Strict variant used by the standalone renderer: every known URL must
    resolve locally and the hash must match."""

    resources = vendor_resources()
    if not resources:
        raise VisualizeAssetError("visualize assets are not bundled")

    def _replace(match: re.Match[str]) -> str:
        entry = resources.get(match.group(1))
        if entry is None:
            return match.group(0)
        tag = match.group(0)
        return re.sub(
            r"""(?is)(\bsrc\s*=\s*["'])%s(["'])""" % re.escape(match.group(1)),
            lambda item: item.group(1) + vendor_data_url(entry) + item.group(2),
            tag,
            count=1,
        )

    return _VENDOR_URL_RE.sub(_replace, html)


def asset_file(name: str) -> Path:
    """Resolve one bundled top-level asset by exact file name."""

    root = asset_root()
    if root is None:
        raise VisualizeAssetError("visualize assets are not bundled")
    if not _SAFE_ASSET_RE.match(name) or "/" in name or "\\" in name:
        raise VisualizeAssetError("invalid asset name")
    path = (root / name).resolve()
    if path.parent != root.resolve() or not path.is_file():
        raise VisualizeAssetError(f"asset not found: {name}")
    return path


def asset_manifest() -> dict[str, Any]:
    """Capability probe listing the bundled runtime and vendor files."""

    root = asset_root()
    if root is None:
        return {"available": False, "assets": [], "vendor": [], "standaloneShell": False}
    vendor = [
        {
            "package": entry.get("package"),
            "version": entry.get("version"),
            "url": entry.get("url"),
            "file": entry.get("file"),
            "sha256": entry.get("sha256"),
            "license": entry.get("license"),
        }
        for entry in vendor_manifest()["resources"]
    ]
    files = ["visualize.css", "visualize.html", "calendar.js", "standalone-shell.js", "standalone-host-bridge.js"]
    return {
        "available": True,
        "assets": [name for name in files if (root / name).is_file()],
        "vendor": vendor,
        "standaloneShell": (root / "standalone-shell.js").is_file(),
        "root": str(root),
    }


def _calendar_script(fragment: str) -> str:
    if not _CALENDAR_TAG_RE.search(fragment):
        return ""
    root = asset_root()
    if root is None or not (root / "calendar.js").is_file():
        return ""
    source = (root / "calendar.js").read_text(encoding="utf-8")
    return "<script>" + source.replace("</script", "<\\/script") + "</script>"


def _drop_unused_kit_assets(html: str, fragment: str) -> str:
    """Keep the export small when the fragment cannot use an optional kit lib."""

    if re.search(r"\bdata-lucide\b|\blucide\.", fragment, re.IGNORECASE) is None:
        html = re.sub(
            r"""(?is)<script\b[^>]*\bid\s*=\s*["']zcode-visualization-lucide["'][^>]*>\s*</script>""",
            "",
            html,
        )
    return html


def build_standalone_export(fragment: str, title: str = "") -> str:
    """Assemble the offline standalone shell around one fragment.

    The returned document is self-contained: the inner kit references only
    local data URLs and the outer shell is inlined.  When the bundled shell is
    absent the caller falls back to the simpler wrapper in :mod:`documents`.
    """

    root = asset_root()
    if root is None:
        raise VisualizeAssetError("visualize assets are not bundled")
    stylesheet = (root / "visualize.css").read_text(encoding="utf-8")
    inner_kit = (root / "visualize.html").read_text(encoding="utf-8")
    host_bridge = (root / "standalone-host-bridge.js").read_text(encoding="utf-8")
    shell = (root / "standalone-shell.js").read_text(encoding="utf-8")
    inner_fragment = _calendar_script(fragment) + fragment
    inner_kit = _drop_unused_kit_assets(inner_kit, fragment)
    inner_html = embed_vendor_scripts(inner_kit.replace(_FRAGMENT_PLACEHOLDER, inner_fragment))
    document_title = escape(title or "Visualization")
    csp = (
        "default-src 'none'; "
        "script-src 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval' data: blob: "
        "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://esm.sh "
        "https://fonts.bunny.net https://fonts.googleapis.com https://fonts.gstatic.com "
        "https://unpkg.com https://zcode.z.ai; "
        "style-src 'unsafe-inline' data: https://cdnjs.cloudflare.com https://cdn.jsdelivr.net "
        "https://esm.sh https://fonts.bunny.net https://fonts.googleapis.com https://fonts.gstatic.com "
        "https://unpkg.com https://zcode.z.ai; "
        "img-src data: blob: https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://esm.sh "
        "https://fonts.gstatic.com https://unpkg.com https://zcode.z.ai; "
        "font-src data: https://fonts.gstatic.com https://fonts.bunny.net; "
        "media-src data: https:; worker-src blob:; connect-src blob: data:; "
        "frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"
    )
    shell_csp = csp.replace("frame-src 'none'", "frame-src 'self'")
    frame_html = (
        "<!doctype html><html lang=\"zh-CN\" data-visualize-standalone><head>"
        "<meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<meta name=\"referrer\" content=\"no-referrer\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{escape(csp, quote=True)}\">"
        f"<title>{document_title}</title><style>{stylesheet}\nhtml>body{{padding:0}}</style></head><body>"
        "<script type=\"application/json\" id=\"zcode-visualization-widget-state\">"
        "{\"widgetState\":null,\"statePersistence\":\"none\"}</script>"
        f"<script>{host_bridge.replace('</script', '<\\/script')}</script>"
        f"{inner_html}</body></html>"
    )
    return (
        "<!doctype html><html lang=\"zh-CN\" data-visualize-standalone><head>"
        "<meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<meta name=\"referrer\" content=\"no-referrer\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{escape(shell_csp, quote=True)}\">"
        f"<title>{document_title}</title>"
        "<style>:root{color-scheme:light dark;background:light-dark(rgb(255 255 255),rgb(24 24 24))}"
        "html,body{margin:0}body{box-sizing:border-box;padding:1rem;background:inherit}"
        "iframe{display:block;width:100%;height:calc(100vh - 2rem);margin:0 auto;border:0}</style></head><body>"
        f"<iframe id=\"zcode-visualization\" sandbox=\"allow-scripts\" referrerpolicy=\"no-referrer\" "
        f"title=\"{document_title}\" data-srcdoc=\"{escape(frame_html)}\"></iframe>"
        # Keep an inert literal copy for source inspection / legacy export
        # checks; a template's scripts never execute.
        f"<template id=\"atlas-visualize-fragment-source\" hidden>{fragment}</template>"
        f"<script>{shell.replace('</script', '<\\/script')}</script></body></html>"
    )