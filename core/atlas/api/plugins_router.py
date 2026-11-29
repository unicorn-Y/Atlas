"""Plugin lifecycle, marketplaces and external import surface (``/api/plugins, /api/plugin-marketplaces, /api/import``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

import asyncio
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta, timezone

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.plugins.registry_install import build_install_plan
from atlas.plugins.registry_plan import attribute_failure
from atlas.plugins.storage import (
    PluginStorageError, plugin_config_options, plugin_storage_usage,
    preview_plugin_config_options, validate_plugin_name, write_plugin_config_options,
)
from atlas.plugins.version_facts import (
    is_valid_version,
    newer_versions,
    select_version,
    version_facts,
)

router = APIRouter()


def _server() -> Any:
    """Late-bound atlas.server: its module globals stay the seam tests patch."""
    import atlas.server

    return atlas.server


def _service(name: str, services: AppServices) -> Any:
    """Resolve an optional service: per-app container first, then the server module."""
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


def _refresh_plugin_sources() -> None:
    """Re-derive the shared skill index after a *per-plugin* generation swap.

    ``_reload_extensions`` is the full reload (dispose every generation + load
    every plugin + rebuild derived sources). A route that already swapped one
    generation must not run it again — that would dispose and rebuild the
    generation it just created. Only the derived source projection is left.
    The compatibility shim keeps route tests with a minimal fake server working.
    """
    refresh = getattr(_server(), "_refresh_extension_sources", None)
    if callable(refresh):
        refresh()


def _fallback_registries(req: dict[str, Any]) -> list[str] | None:
    """Validate the public-registry alternatives an install request may use."""
    value = req.get("fallbackRegistries")
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise HTTPException(
            status_code=422, detail="fallbackRegistries must be a list of registry URLs",
        )
    if len(value) > 8:
        raise HTTPException(
            status_code=422, detail="fallbackRegistries accepts at most 8 entries",
        )
    return value



@router.get("/api/plugins")
async def list_plugins(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    """List discovered local plugin bundles with their runtime state."""
    if plugin_runtime is None:
        return {"plugins": []}
    try:
        return {"plugins": plugin_runtime.discover(workspace)}
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/plugins/effective")
async def effective_plugins(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return only plugins enabled for the requested session workspace."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"plugins": []}
    try:
        return {"plugins": plugin_runtime.get_effective_plugins(workspace)}
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/plugins/active-tools")
async def active_plugin_tools(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return loaded plugin contributions visible to a workspace session."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"tools": []}
    try:
        return {"tools": plugin_runtime.get_active_tools(workspace)}
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/plugins/references")
async def plugin_references(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
    include_disabled: bool = Query(default=True),
) -> dict[str, Any]:
    """Return a categorized, collision-safe directory of plugin references.

    Each row carries the diagnostics a session-level catalog needs:
    ``conflict``/``ambiguous`` for duplicate names, ``disabled_in_session`` when
    the owning plugin is off in the requested workspace, and
    ``untrusted_source`` when the plugin has no official attestation. This is
    the reference catalog ZCode uses to warn before a plugin-qualified name is
    selected; it grants no execution rights.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"references": [], "catalogRevision": 0, "generatedAt": None}
    references: list[dict[str, Any]] = []
    for plugin in plugin_runtime.discover(workspace):
        plugin_name = str(plugin.get("name") or "")
        enabled = bool(plugin.get("enabled", True))
        if not include_disabled and not enabled:
            continue
        source = str(plugin.get("source") or "")
        trusted_source = bool(plugin.get("official")) or source in {"bundled", "builtin"}
        for category, key in (
            ("skill", "skills"), ("command", "commands"), ("agent", "agents"),
            ("mcp", "mcp_servers"),
        ):
            values = plugin.get(key, [])
            if not isinstance(values, list):
                continue
            for value in values:
                name = str(value)
                references.append({
                    "id": f"plugin:{plugin_name}:{category}:{name}",
                    "name": name, "category": category, "plugin": plugin_name,
                    "qualifiedName": f"{plugin_name}/{name}",
                    "enabled": enabled,
                    "disabled_in_session": not enabled,
                    "untrusted_source": not trusted_source,
                    "source": source,
                })
    counts: dict[tuple[str, str], int] = {}
    for item in references:
        key = (str(item["category"]), str(item["name"]).casefold())
        counts[key] = counts.get(key, 0) + 1
    for item in references:
        ambiguous = counts[(str(item["category"]), str(item["name"]).casefold())] > 1
        item["ambiguous"] = ambiguous
        item["conflict"] = ambiguous
        item["displayName"] = item["qualifiedName"] if ambiguous else item["name"]
        item["reason"] = (
            "ambiguous plugin reference" if ambiguous
            else "plugin disabled in this workspace" if item["disabled_in_session"]
            else "plugin source is not official" if item["untrusted_source"]
            else ""
        )
    return {
        "references": references,
        "catalogRevision": int(getattr(plugin_runtime, "_revision", 0) or 0),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/plugins/official/catalog")
async def official_plugin_catalog(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Bundled first-party plugin seed catalog merged with installed state.

    Atlas does not host a plugin CDN; this endpoint exposes the bundled
    definitions and required seed paths so the settings UI can show what is
    installed, what is incomplete, and what is only a seed reference. When
    ``plugins.official.cdn_url`` and a pinned public key are configured, the
    catalog is refreshed from the CDN with a signature check and a
    last-known-good cache; any failure falls back to the bundled seed.
    """
    from atlas.plugins.official_catalog import (
        load_official_cdn_manifest,
        official_catalog,
        parse_cdn_manifest,
    )

    plugin_runtime = _service("plugin_runtime", services)
    cdn_url = ""
    manifest_path = ""
    public_key = ""
    config = None
    try:
        from atlas.config import get_config

        config = get_config()
        cdn_url = str(config.get("plugins.official.cdn_url", "") or "")
        manifest_path = str(config.get("plugins.official.cdn_manifest_path", "") or "")
        public_key = str(config.get("plugins.official.cdn_public_key", "") or "")
    except (ImportError, ValueError, TypeError):
        config = None
    cdn_manifest = None
    cdn_source = "bundled"
    cdn_error: str | None = None
    if manifest_path:
        # A pre-fetched (offline) CDN document is parsed fail-closed; a bad file
        # leaves the bundled seed untouched rather than failing the route.
        try:
            from pathlib import Path

            payload = json.loads(Path(manifest_path).expanduser().read_text(encoding="utf-8"))
            cdn_manifest = parse_cdn_manifest(payload, public_key=public_key or None)
            cdn_source = "file"
        except (OSError, ValueError, TypeError) as exc:
            cdn_manifest = None
            cdn_error = f"离线 CDN 清单不可用：{exc}"
    elif cdn_url:
        resolution = await load_official_cdn_manifest(config)
        cdn_manifest = resolution.get("manifest")
        cdn_source = str(resolution.get("source") or "bundled")
        cdn_error = resolution.get("error")
    return official_catalog(
        plugin_runtime,
        cdn_url=cdn_url or None,
        cdn_manifest=cdn_manifest,
        cdn_source=cdn_source,
        cdn_error=cdn_error,
    )


@router.get("/api/plugins/inventory")
async def plugin_inventory(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """DSH-shaped inventory snapshot: entry id, enablement, fiber phase, trust.

    Every generation the runtime owns reports ``active``/``failed``/``null``
    plus the reverse-order release evidence of the previous one, so the
    desktop can prove that a disable/reload actually withdrew contributions.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"managementAvailable": False, "snapshotVersion": 1, "entries": []}
    return plugin_runtime.inventory()


@router.post("/api/plugins/reload")
async def reload_all_plugins(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """The single full-reload path: dispose every generation, then load again.

    Per-plugin routes use ``PluginRuntime.reload``; this route is the
    authoritative "re-read everything" operation and delegates to the server's
    one implementation (``_reload_extensions``) rather than growing a second
    load loop that could disagree with the lifespan's wiring.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    report = await _server()._reload_extensions()
    return {"ok": True, "report": report, "inventory": plugin_runtime.inventory()}


class ProviderKindSwitchBody(BaseModel):
    """Body of the explicit provider selection route."""

    provider: str = Field(min_length=1)


@router.get("/api/plugins/provider-kinds")
async def list_provider_kinds(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Every provider kind, its contributions and the single active selection.

    Registered before the ``/api/plugins/{name}/...`` routes so the static
    ``provider-kinds`` segment is never captured as a plugin name.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    try:
        return await asyncio.to_thread(plugin_runtime.provider_kinds_snapshot)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/plugins/provider-kinds/{kind}")
async def switch_provider_kind(
    kind: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    req: ProviderKindSwitchBody,
) -> dict[str, Any]:
    """Select one provider for *kind*.

    Selection is explicit and does not depend on ``plugins.enabled``; an
    unknown kind/provider or an unavailable provider is a 422, never a 500.
    The report field matches ``install-local`` so the desktop performs the same
    post-switch extension refresh.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    try:
        result = await asyncio.to_thread(
            plugin_runtime.set_provider_active, kind, req.provider,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result["report"] = await _server()._reload_extensions()
    return result


@router.get("/api/plugins/{name}/storage")
async def plugin_storage(
    name: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Footprint of a plugin's isolated data directory.

    The data directory is separate from the install directory on purpose; the
    install tree is replaced wholesale on update, so anything durable lives in
    ``<data root>/plugin-data/<name>``. Invalid names are 400, a plugin the
    runtime does not know is 404.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    try:
        validate_plugin_name(name)
    except PluginStorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    known = any(item.get("name") == name for item in plugin_runtime.discover())
    if not known:
        raise HTTPException(status_code=404, detail=f"plugin not found: {name}")
    try:
        usage = await asyncio.to_thread(plugin_storage_usage, name)
    except PluginStorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**usage, "name": name}


@router.get("/api/plugins/{name}/config")
async def get_plugin_private_config(
    name: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    scope: str = Query(default="user"),
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """Read options and the manifest ``userConfig`` schema for one plugin.

    ``fields`` tells the settings editor which controls to render; ``options``
    carries the saved values (scrubbed of credential-like material).
    """
    try:
        options = await asyncio.to_thread(
            plugin_config_options, name, scope=scope, workspace=workspace,
        )
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    plugin_runtime = _service("plugin_runtime", services)
    fields: list[dict[str, Any]] = []
    if plugin_runtime is not None:
        try:
            schema = await asyncio.to_thread(plugin_runtime.user_config_schema, name)
            fields = schema.get("fields", []) if isinstance(schema, dict) else []
        except (KeyError, OSError, ValueError, RuntimeError):
            fields = []
    from atlas.secrets_store import scrub

    return scrub({
        "name": name, "scope": scope, "options": options,
        "configured_keys": sorted(options), "fields": fields,
    })


@router.put("/api/plugins/{name}/config")
async def update_plugin_private_config(
    name: str,
    req: dict[str, Any],
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Preview or atomically apply a patch to private plugin options.

    ``dryRun=true`` validates the full request and returns the projected value,
    but performs no filesystem writes.
    """
    scope = req.get("scope", "user")
    workspace = req.get("workspace")
    if not isinstance(scope, str):
        raise HTTPException(status_code=422, detail="scope must be 'user' or 'workspace'")
    dry_run = req.get("dryRun", False)
    if not isinstance(dry_run, bool):
        raise HTTPException(status_code=422, detail="dryRun must be a boolean")
    try:
        writer = preview_plugin_config_options if dry_run else write_plugin_config_options
        result = await asyncio.to_thread(
            writer, name, scope=scope, workspace=workspace,
            options=req.get("options"), clear_option_keys=req.get("clearOptionKeys"),
        )
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    from atlas.secrets_store import scrub

    return scrub(result)


@router.get("/api/plugins/config-layers")
async def get_plugin_config_layers(
    services: Annotated[AppServices, Depends(get_app_services)],
    profile: str | None = None,
    bundle: str | None = None,
) -> dict[str, Any]:
    """Read-only preview of the ordered profile → bundle → row-patch layers.

    Same composition as ``atlas plugins dump-config`` (``PluginRuntime
    .config_layers``), exposed over HTTP so the desktop can show what the
    effective configuration would be without writing anything. Config values
    can carry secrets, so the snapshot goes through ``scrub`` before it
    leaves the process.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    profile_name = profile.strip() if isinstance(profile, str) else None
    bundle_name = bundle.strip() if isinstance(bundle, str) else None
    try:
        layers = await asyncio.to_thread(
            plugin_runtime.config_layers,
            profile_name or None, bundle_name or None,
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from atlas.secrets_store import scrub

    return scrub(layers)


@router.post("/api/plugins/check-updates")
async def check_plugin_updates(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Refresh remote Git source state and return any retryable network failures."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        updates = await asyncio.to_thread(plugin_runtime.check_updates)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=502, detail=f"插件来源检查失败：{exc}") from exc
    return {"updates": updates, "plugins": plugin_runtime.discover()}


#: Registry reads are bounded: an oversized answer is refused rather than
#: parsed, and a slow registry cannot hold the request open forever.
_REGISTRY_TIMEOUT_SECONDS = 15
_REGISTRY_MAX_BYTES = 8 * 1024 * 1024
_PACKAGE_NAME_RE = re.compile(
    r"^(?:@[A-Za-z0-9][A-Za-z0-9._~-]*/)?[A-Za-z0-9][A-Za-z0-9._~-]*$"
)


class _RegistryNotFoundError(Exception):
    """The registry answered 404 for the package."""


class _RegistryUpstreamError(Exception):
    """The registry could not be read (HTTP error, timeout, malformed JSON)."""

    def __init__(self, message: str, *, kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind


def _normalize_registry(registry: str) -> str:
    """Accept only a credential-free http(s) registry base with a trailing slash."""
    value = registry.strip()
    if not value or any(ord(char) < 32 or char == " " for char in value):
        raise ValueError("registry must be a non-empty http(s) URL")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("registry must be an http(s) URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("registry URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("registry URL must not contain a query or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("registry URL has an invalid port") from exc
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _packument_url(registry: str, name: str) -> str:
    """The packument URL for a package name; scoped names are percent-encoded."""
    if len(name) > 214 or not _PACKAGE_NAME_RE.fullmatch(name):
        raise ValueError("invalid package name")
    return registry + urllib.parse.quote(name, safe="@")


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a registry redirect only when its origin is unchanged.

    A packument read is authorised for one registry origin. Letting a redirect
    hand the read to another host would silently bypass that choice (and could
    be used to reach an internal address); such a redirect is refused instead.
    """

    def __init__(self, origin: tuple[str, str | None, int | None]) -> None:
        self._origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        target = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        if (target.scheme, target.hostname, target.port) != self._origin:
            raise urllib.error.HTTPError(
                newurl, code, "cross-origin redirect refused", headers, fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_packument(registry: str, name: str) -> dict[str, Any]:
    """Fetch one packument with a timeout and size cap; no credentials are sent."""
    url = _packument_url(registry, name)
    parsed = urllib.parse.urlsplit(url)
    origin = (parsed.scheme, parsed.hostname, parsed.port)
    opener = urllib.request.build_opener(_SameOriginRedirectHandler(origin))
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "atlas-plugin-registry/1.0"},
    )
    try:
        with opener.open(request, timeout=_REGISTRY_TIMEOUT_SECONDS) as response:
            final = urllib.parse.urlsplit(response.geturl())
            if (final.scheme, final.hostname, final.port) != origin:
                raise _RegistryUpstreamError(
                    "registry redirected to a different origin", kind="other",
                )
            body = response.read(_REGISTRY_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise _RegistryNotFoundError(name) from exc
        kind = "network" if 500 <= int(exc.code) <= 599 else "other"
        raise _RegistryUpstreamError(
            f"registry answered HTTP {exc.code}", kind=kind,
        ) from exc
    except (OSError, ValueError) as exc:
        # The exception text can name the private registry; keep only its type.
        text = str(exc).lower()
        kind = "timeout" if isinstance(exc, TimeoutError) or "timed out" in text else "network"
        raise _RegistryUpstreamError(
            f"registry request failed: {type(exc).__name__}", kind=kind,
        ) from exc
    if len(body) > _REGISTRY_MAX_BYTES:
        raise _RegistryUpstreamError("registry answer is too large")
    try:
        answer = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise _RegistryUpstreamError("registry answered invalid JSON") from exc
    if not isinstance(answer, dict):
        raise _RegistryUpstreamError("registry answered a non-object packument")
    return answer


@router.get("/api/plugins/registry/versions")
async def list_registry_versions(
    name: str,
    registry: str,
    installed: str,
    version: str | None = None,
    fallback_registries: Annotated[list[str] | None, Query(alias="fallbackRegistries")] = None,
) -> dict[str, Any]:
    """Read a registry packument: newer versions plus the facts that gate updates.

    Read-only and network-bounded. It is deliberately not gated on
    ``plugin_runtime``: version facts do not need an installed plugin, and the
    route must stay usable while the plugin installer is unavailable.

    Registry selection uses the same plan as an install request: a requested
    registry is asked first, and only a request the configured set authorises
    (the public primary or an explicit ``fallbackRegistries`` entry) may move
    on to the next registry after a retryable failure. A private/explicit
    registry is therefore asked alone and never falls through to a public one.
    """
    name = name.strip()
    if len(name) > 214 or not _PACKAGE_NAME_RE.fullmatch(name):
        raise HTTPException(status_code=400, detail="invalid package name")
    try:
        base = _normalize_registry(registry)
        fallbacks = [
            _normalize_registry(item) for item in (fallback_registries or [])
        ]
        if len(fallbacks) > 8:
            raise ValueError("fallbackRegistries accepts at most 8 entries")
        plan, attempt_urls = build_install_plan(
            name, registry=base, fallback_registries=fallbacks,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    installed = installed.strip()
    if not is_valid_version(installed):
        raise HTTPException(status_code=422, detail="installed must be a semver version")
    if version is not None:
        version = version.strip()
        if not is_valid_version(version):
            raise HTTPException(status_code=422, detail="version must be a semver version")

    attempts: list[dict[str, Any]] = []
    packument: dict[str, Any] | None = None
    final_registry: str | None = None
    last_kind = "other"
    for index, normalized in enumerate(plan.registries):
        raw = attempt_urls[index] if attempt_urls[index] is not None else normalized
        try:
            fetched = await asyncio.to_thread(_fetch_packument, raw, name)
        except _RegistryNotFoundError:
            kind, message = "not-found", "registry answered HTTP 404"
        except _RegistryUpstreamError as exc:
            kind, message = exc.kind, str(exc)
        else:
            attempts.append({
                "registry": normalized, "ok": True,
                "failureKind": None, "attribution": None,
            })
            packument, final_registry = fetched, normalized
            break
        attribution = attribute_failure(kind, message, name, registry=raw)
        attempts.append({
            "registry": normalized, "ok": False,
            "failureKind": kind, "attribution": attribution,
        })
        last_kind = kind
        has_next = index + 1 < len(plan.registries)
        if not (has_next and plan.retry_allowed(attribution)):
            break
    if packument is None or final_registry is None:
        if last_kind == "not-found":
            raise HTTPException(status_code=404, detail=f"包不存在：{name}")
        raise HTTPException(status_code=502, detail="注册表读取失败")

    versions = packument.get("versions")
    if not isinstance(versions, dict) or not versions:
        raise HTTPException(status_code=502, detail="注册表未返回任何版本")
    try:
        target = select_version(packument, version=version)
        facts = version_facts(packument, version=target)
    except ValueError as exc:
        if version is not None:
            raise HTTPException(status_code=404, detail=f"版本不存在：{version}") from exc
        raise HTTPException(status_code=502, detail=f"注册表版本数据不可用：{exc}") from exc
    return {
        "name": name,
        "registry": final_registry,
        "registryPlan": plan.to_dict(),
        "registryAttempts": attempts,
        "installed": installed,
        "target_version": target,
        "newer_versions": newer_versions(installed, list(versions)),
        "facts": facts,
    }


@router.post("/api/plugins/validate")
async def validate_plugin_manifest(
    services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    source = str(req.get("source") or req.get("path") or "").strip()
    if not source:
        raise HTTPException(status_code=422, detail="source is required")
    try:
        return await asyncio.to_thread(plugin_runtime.validate, source)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"插件清单校验失败：{exc}") from exc


@router.post("/api/plugins/install-local")
async def install_local_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    """Install a plugin from a local directory into the user plugin folder."""
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    source = str(req.get("path", ""))
    if not source:
        raise HTTPException(status_code=400, detail="path is required")
    try:
        validation = await asyncio.to_thread(plugin_runtime.validate_source, source)
        if not validation["valid"]:
            raise HTTPException(status_code=422, detail={"message": "插件清单校验未通过", "validation": validation})
        result = plugin_runtime.install_local(source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["report"] = await _server()._reload_extensions()
    return result


@router.post("/api/plugins/install")
async def install_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    source = str(req.get("source", "")).strip()
    if not source:
        raise HTTPException(status_code=422, detail="source is required")
    try:
        source_type = str(req.get("sourceType") or plugin_runtime._infer_install_source_type(source))
        if source_type not in {"local", "git", "npm"}:
            raise HTTPException(status_code=422, detail="unsupported sourceType")
        # Local manifests are cheap and immutable enough to preflight here.
        # Remote sources are resolved inside the cancellable request task.
        if source_type == "local" and Path(source).expanduser().exists():
            validation = await asyncio.to_thread(plugin_runtime.validate, source)
            if not validation["valid"]:
                raise HTTPException(status_code=422, detail={"message": "插件清单校验未通过", "validation": validation})
        return await plugin_runtime.start_install_operation(
            source, ref=req.get("ref"), registry=req.get("registry"),
            fallback_registries=_fallback_registries(req), request_id=req.get("requestId"),
            on_complete=_server()._reload_extensions, source_type=source_type,
            approval_profile=req.get("approvalProfile") or req.get("profile"),
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/plugins/install/{request_id}")
async def wait_plugin_install(
    request_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    wait_ms: int = 1000,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    if wait_ms < 0 or wait_ms > 30_000:
        raise HTTPException(status_code=422, detail="wait_ms must be between 0 and 30000")
    return await plugin_runtime.wait_install_operation(request_id, wait_seconds=wait_ms / 1000)


@router.post("/api/plugins/install/{request_id}/cancel")
async def cancel_plugin_install(
    request_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    return await plugin_runtime.cancel_install_operation(request_id)


@router.post("/api/plugins/script-approvals")
async def grant_plugin_script_approval(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    package_name = str(req.get("packageName") or "")
    days = req.get("days", 30)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        raise HTTPException(status_code=422, detail="days must be between 1 and 365")
    request_id = str(req.get("requestId") or "")
    if not request_id:
        raise HTTPException(status_code=422, detail="requestId is required")
    expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    try:
        return plugin_runtime.grant_script_approval(
            package_name, expires_at=expires_at, request_id=request_id,
            profile=req.get("profile"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/plugins/{name}/update")
async def update_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    if not hasattr(plugin_runtime, "start_update_operation"):
        raise HTTPException(
            status_code=501, detail="governed plugin updates are unavailable",
        )
    try:
        request = req if isinstance(req, dict) else {}
        # An upgrade runs the same staged transaction as a first install:
        # dependencies are reinstalled, a new build script needs the profile's
        # approval, and a failure restores the previous version and generation.
        operation = await plugin_runtime.start_update_operation(
            name, request_id=request.get("requestId"),
            on_complete=_server()._reload_extensions,
            approval_profile=request.get("approvalProfile") or request.get("profile"),
        )
        snapshot = await plugin_runtime.wait_install_operation(
            str(operation.get("requestId") or ""), wait_seconds=120,
        )
        if str(snapshot.get("status") or "") in {"failed", "cancelled"}:
            raise HTTPException(status_code=400, detail={
                "message": str(snapshot.get("error") or snapshot.get("status")),
                **snapshot,
            })
    except HTTPException:
        raise
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**snapshot, "name": name}


@router.delete("/api/plugins/{name}")
async def uninstall_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        # The async form disposes the generation on this loop (a hook handler or
        # MCP disconnect is awaitable) before the directory disappears.
        if hasattr(plugin_runtime, "uninstall_plugin"):
            removed = await plugin_runtime.uninstall_plugin(name)
        else:
            removed = await asyncio.to_thread(plugin_runtime.uninstall, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="插件不存在")
    detail = getattr(plugin_runtime, "_release_reports", {}).get(name)
    return {"name": name, "removed": True, "released": detail,
            "report": await _server()._reload_extensions()}


@router.post("/api/plugins/{name}/reload")
async def reload_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Swap one plugin's generation without restarting the backend.

    This is the per-plugin half of the single reload path: ``PluginRuntime
    .reload`` builds the new generation, disposes the old one through its
    disposer stack (newest registration first) and applies the new one. The
    route then re-derives only the shared source index — calling the full
    ``_reload_extensions`` here would dispose the generation we just created.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        result = await plugin_runtime.reload(name)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not result.get("ok"):
        # A compatibility failure may have disposed the old plugin generation;
        # withdraw its derived skill sources before returning the error so the
        # shared providers match the runtime's actual loaded state.
        _refresh_plugin_sources()
        status = 404 if "not found" in str(result.get("error", "")) else 400
        raise HTTPException(status_code=status, detail=result.get("error"))
    _refresh_plugin_sources()
    return result


@router.get("/api/plugins/{name}/trust")
async def get_plugin_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Per-kind authorization for a plugin's executable contributions.

    ``hooks``/``mcp`` are ``False`` for every installed plugin until the user
    grants them; the fingerprint is what the grant must present, so an approval
    can never authorize a different hook/MCP surface.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return plugin_runtime.trust_status(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc


class PluginTrustRequest(BaseModel):
    """An explicit user grant; the fingerprint is the reviewed surface."""

    trusted: bool
    fingerprint: str = Field(min_length=64, max_length=64)
    hooks: bool | None = None
    mcp: bool | None = None


@router.put("/api/plugins/{name}/trust")
async def grant_plugin_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    request: PluginTrustRequest,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    if request.trusted is not True:
        raise HTTPException(
            status_code=422,
            detail="trusted=true is required; use DELETE to revoke a grant",
        )
    hooks = True if request.hooks is None and request.mcp is None else bool(request.hooks)
    mcp = True if request.hooks is None and request.mcp is None else bool(request.mcp)
    if not (hooks or mcp):
        raise HTTPException(status_code=422, detail="grant hooks or mcp")
    try:
        status = plugin_runtime.grant_plugin_trust(
            name, fingerprint=request.fingerprint, hooks=hooks, mcp=mcp,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    applied = await plugin_runtime.apply_trust_state(name)
    return {"trust": status, "applied": applied}


@router.delete("/api/plugins/{name}/trust")
async def revoke_plugin_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    hooks: bool = True,
    mcp: bool = True,
) -> dict[str, Any]:
    """Withdraw a grant and immediately dispose what it authorized."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        status = plugin_runtime.revoke_plugin_trust(name, hooks=hooks, mcp=mcp)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    applied = await plugin_runtime.apply_trust_state(name)
    return {"trust": status, "applied": applied}


@router.get("/api/plugin-marketplaces/{name}/index")
async def get_marketplace_index(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Validated catalog facts (format, trust, diagnostics) for one marketplace."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return await asyncio.to_thread(plugin_runtime.market_index_status, name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0] if exc.args else exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/plugins/{name}/patches")
async def list_plugin_patches(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """List local overrides that survive an upgrade of this plugin."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return plugin_runtime.list_patches(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc


@router.put("/api/plugins/{name}/patches")
async def write_plugin_patch(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    req: dict[str, Any],
) -> dict[str, Any]:
    """Save a local edit as a patch instead of editing the installed file.

    Editing ``plugins/<name>/skills/x/SKILL.md`` directly looks like it works and
    then loses the change on the next upgrade, because ``_copy_replace`` swaps the
    directory. Writing here keeps the original recoverable and re-applies the edit
    after upgrading, which is the behaviour a user expects from "my tweak".

    The response carries the re-load report because a patched ``SKILL.md`` that
    nobody re-read is invisible until restart; reloading here makes the edit
    actually take effect in the running process.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    relative = str(req.get("path") or "").strip()
    content = req.get("content")
    if not relative or not isinstance(content, str):
        raise HTTPException(status_code=400, detail="需要 path 与 content")
    try:
        result = plugin_runtime.patch_file(
            name, relative, content, note=str(req.get("note") or ""),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    report = await plugin_runtime.reload(name)
    _refresh_plugin_sources()
    return {**result, "report": report, "reload": report}


@router.delete("/api/plugins/{name}/patches")
async def revert_plugin_patch(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    path: str | None = None,
) -> dict[str, Any]:
    """Drop one override (``?path=``) or every override for the plugin."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        result = plugin_runtime.revert_patch(name, path or None)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    report = await plugin_runtime.reload(name)
    _refresh_plugin_sources()
    return {**result, "report": report}


@router.get("/api/plugins/{name}/file")
async def read_plugin_file(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    path: str,
) -> dict[str, Any]:
    """Read a plugin file *as it currently behaves*, patch included.

    Reading the file off disk would show the shipped bytes while the plugin runs
    the patched ones — the reader and the runtime would disagree, which is how a
    patch ends up looking like it did nothing.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        content = plugin_runtime.effective_text(name, path)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="插件不存在") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="文件不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "path": path, "content": content}


@router.get("/api/plugin-marketplaces")
async def list_plugin_marketplaces(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    return {"marketplaces": plugin_runtime.list_marketplaces() if plugin_runtime else []}


@router.post("/api/plugin-marketplaces")
async def add_plugin_marketplace(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return await asyncio.to_thread(
            plugin_runtime.add_marketplace, str(req.get("source", "")),
            name=req.get("name"), ref=req.get("ref"),
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/plugin-marketplaces/{name}/update")
async def update_plugin_marketplace(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Update a registered git marketplace without accepting a caller-supplied path."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return await asyncio.to_thread(plugin_runtime.update_marketplace, name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0] if exc.args else exc)) from exc
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/plugin-marketplaces/{name}")
async def remove_plugin_marketplace(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    plugins: str = Query(default="keep", pattern="^(keep|uninstall)$"),
) -> dict[str, Any]:
    """Remove a registered marketplace source.

    Installed plugins are preserved by default; ``plugins=uninstall`` removes
    only plugins that were installed from this marketplace.
    """
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return await asyncio.to_thread(
            plugin_runtime.remove_marketplace, name, uninstall_plugins=plugins == "uninstall",
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0] if exc.args else exc)) from exc
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/plugin-marketplaces/{name}/plugins")
async def list_marketplace_plugins(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        return {"plugins": plugin_runtime.list_marketplace_plugins(name)}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0] if exc.args else exc)) from exc


@router.post("/api/plugin-marketplaces/{name}/install")
async def install_marketplace_plugin(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        plugin_name = str(req.get("plugin", ""))
        if not plugin_name:
            raise HTTPException(status_code=422, detail="plugin is required")
        result = await plugin_runtime.start_install_operation(
            f"marketplace:{name}/{plugin_name}", request_id=req.get("requestId"),
            source_type="marketplace", marketplace=name, plugin_name=plugin_name,
            registry=req.get("registry"), fallback_registries=_fallback_registries(req),
            on_complete=_server()._reload_extensions,
            approval_profile=req.get("approvalProfile") or req.get("profile"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0] if exc.args else exc)) from exc
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@router.post("/api/plugins/{name}/enabled")
async def set_plugin_enabled(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    """Set a user or workspace plugin toggle; only user toggles reload runtime."""
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    scope = req.get("scope", "user")
    workspace = req.get("workspace")
    if scope not in {"user", "workspace"}:
        raise HTTPException(status_code=422, detail="scope must be 'user' or 'workspace'")
    if scope == "workspace" and (not isinstance(workspace, str) or not workspace.strip()):
        raise HTTPException(status_code=422, detail="workspace is required for workspace scope")
    if scope == "user" and workspace is not None:
        raise HTTPException(status_code=422, detail="workspace is only valid with workspace scope")
    try:
        all_plugins = plugin_runtime.discover()
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not any(item["name"] == name for item in all_plugins):
        raise HTTPException(status_code=404, detail="插件不存在")
    enabled = bool(req.get("enabled", True))
    if enabled:
        plugin = next(item for item in all_plugins if item["name"] == name)
        validation = await asyncio.to_thread(plugin_runtime.validate, str(plugin["path"]))
        if not validation["valid"]:
            raise HTTPException(status_code=409, detail={"message": "插件清单校验未通过，已保持停用", "validation": validation})
    if scope == "workspace":
        try:
            await plugin_runtime.set_enabled(name, enabled, workspace=workspace)
            effective = next(item for item in plugin_runtime.discover(workspace) if item["name"] == name)
        except PluginStorageError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "name": name, "enabled": effective["enabled"], "user_enabled": effective["user_enabled"],
            "enabled_scope": effective["enabled_scope"], "inherited": effective["enabled_inherited"],
            "applied": False, "restart_required": False,
            "runtime_scope": "process", "message": "工作区覆盖已保存；插件贡献仍按用户级进程设置加载",
        }
    await plugin_runtime.set_enabled(name, enabled)
    report = await _server()._reload_extensions()
    skipped = {item.get("name") for item in report.get("skipped", [])
               if isinstance(item, dict)}
    applied = (
        name in report.get("loaded", []) if enabled
        else name in skipped and not report.get("errors", {}).get(name)
    )
    return {
        "name": name, "enabled": enabled, "applied": applied,
        "restart_required": False, "report": report,
    }


@router.delete("/api/plugins/{name}/enabled")
async def inherit_plugin_enabled(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    workspace: str = Query(...),
) -> dict[str, Any]:
    """Clear a workspace plugin toggle so it inherits the user setting."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    if not any(item["name"] == name for item in plugin_runtime.discover()):
        raise HTTPException(status_code=404, detail="插件不存在")
    try:
        plugin_runtime.inherit_enabled(name, workspace)
        effective = next(item for item in plugin_runtime.discover(workspace) if item["name"] == name)
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "name": name, "enabled": effective["enabled"], "user_enabled": effective["user_enabled"],
        "enabled_scope": effective["enabled_scope"], "inherited": True,
    }


@router.post("/api/plugins/{name}/compatibility-exemption")
async def grant_plugin_compatibility_exemption(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    if req.get("acceptRisk") is not True:
        raise HTTPException(status_code=422, detail="acceptRisk=true is required")
    try:
        issue = await asyncio.to_thread(
            plugin_runtime.grant_compatibility_exemption,
            name, str(req.get("pluginVersion") or ""), str(req.get("runtimeVersion") or ""),
            accept_risk=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"name": name, "compatibility": issue,
            "report": await _server()._reload_extensions()}


@router.delete("/api/plugins/{name}/compatibility-exemption")
async def revoke_plugin_compatibility_exemption(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: dict[str, Any],
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="Plugin runtime unavailable")
    try:
        issue = await asyncio.to_thread(
            plugin_runtime.revoke_compatibility_exemption,
            name, str(req.get("pluginVersion") or ""), str(req.get("runtimeVersion") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"name": name, "compatibility": issue,
            "report": await _server()._reload_extensions()}


_EXTERNAL_IMPORT_SOURCES = {
    "claude", "codex", "openclaw",
    "windsurf", "continue", "goose", "qwen", "opencode",
    "trae", "kiro", "roo", "augment", "codebuddy",
}
_SOURCE_HINT = "source must be one of: " + ", ".join(sorted(_EXTERNAL_IMPORT_SOURCES))


@router.get("/api/import/external/scan")
async def scan_external_import(
    services: Annotated[AppServices, Depends(get_app_services)],
    source: str, workspace: str | None = None,
) -> dict[str, Any]:
    """Scan a supported external agent profile and list importable items."""
    if source not in _EXTERNAL_IMPORT_SOURCES:
        raise HTTPException(status_code=422, detail=_SOURCE_HINT)
    try:
        from atlas.runtime.external_import import scan_external
    except ImportError as exc:
        raise HTTPException(
            status_code=503, detail=f"external import module unavailable: {exc}",
        ) from exc
    return await asyncio.to_thread(
        scan_external, source,
        workspace=Path(workspace).expanduser() if workspace else None,
    )


@router.post("/api/import/external")
async def run_external_import(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Import user-selected items from a supported external agent; source dirs are read-only."""
    source = str(req.get("source", ""))
    items = req.get("items")
    if source not in _EXTERNAL_IMPORT_SOURCES or not isinstance(items, list):
        raise HTTPException(
            status_code=422,
            detail=f"{_SOURCE_HINT} and items must be a list",
        )
    try:
        from atlas.runtime.external_import import import_external
    except ImportError as exc:
        raise HTTPException(
            status_code=503, detail=f"external import module unavailable: {exc}",
        ) from exc
    return await asyncio.to_thread(
        import_external, source, items,
        workspace=Path(str(req["workspace"])).expanduser() if req.get("workspace") else None,
    )
