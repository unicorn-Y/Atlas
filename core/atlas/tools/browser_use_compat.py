# Ported from anomalyco/opencode@7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937: packages/plugin-browser/src/rpc.ts (MIT)
"""Best-effort Python compatibility layer for ZCode Browser Use.

Source: zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f,
``apps/zcode-cli/packages/browser-use-plugin/docs/overview.md`` (Apache-2.0).
This implements the documented operation names and safety behavior against
Atlas's existing X2 browser session; no upstream source code is copied.

This layer reuses Atlas's real surfaces where they exist: the embedded
browser-panel tab registry for ``user.openTabs`` / ``user.claimTab`` /
deliverables, the takeover settings for backend selection, and the
agent-browser ``record`` command for WebM video. It never fabricates a pane,
tab ownership, or video file when the active runtime cannot provide one.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import mimetypes
import re
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_RUNTIME_ID = "atlas-x2"
_WAIT_CAP_MS = 3000
_SCREENSHOT_MAX_BYTES = 8 * 1024 * 1024
_VIDEO_MAX_BYTES = 256 * 1024 * 1024
_VIEWPORT_MIN = 320
_VIEWPORT_MAX_WIDTH = 3840
_VIEWPORT_MAX_HEIGHT = 2160

# Active/finished WebM captures keyed by Atlas recording id. ``_VIDEO_BY_TASK``
# is the one live capture per browser session (ZCode allows one recording per tab).
_VIDEO_LOCK = threading.RLock()
_VIDEO_RECORDINGS: dict[str, dict[str, Any]] = {}
_VIDEO_BY_TASK: dict[str, str] = {}
# Deliverables for tabs that live in the agent-browser session (no panel entry).
_AGENT_DELIVERABLES: dict[str, dict[str, Any]] = {}

# Turn-local browser markers: a final turn screenshot is appended only when a
# browser tab was actually used during that turn. Markers are bounded, expire,
# and are consumed exactly once so a retry cannot produce a duplicate capture.
_TURN_LOCK = threading.RLock()
_TURN_MARKERS: dict[str, float] = {}
_MAX_TURN_MARKERS = 512
_TURN_MARKER_TTL_SECONDS = 3600.0


def _ok(data: Any = None, **fields: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        return {"success": True, **data, **fields}
    if data is None:
        return {"success": True, **fields}
    return {"success": True, "result": data, **fields}


def _error(message: str, code: str = "browser_use_error", **fields: Any) -> dict[str, Any]:
    return {"success": False, "error": str(message), "code": code, **fields}


def _optional_backend_errors() -> tuple[type[Exception], ...]:
    """Failures optional browser/SSH backends can raise; asyncssh stays lazily imported."""
    base: tuple[type[Exception], ...] = (
        OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError,
        AssertionError,
    )
    try:
        import asyncssh
    except ImportError:
        return base
    return (asyncssh.Error, *base)


def _as_result(value: Any) -> dict[str, Any]:
    """Normalize X2's ``{data, content, is_error}`` and Atlas CLI results."""
    if not isinstance(value, dict):
        return _ok(value)
    if "data" in value and "is_error" in value:
        data = value.get("data")
        if value.get("is_error"):
            data = data if isinstance(data, dict) else {"error": str(data or "browser action failed")}
            return _error(str(data.get("error") or "browser action failed"),
                          str(data.get("code") or "browser_use_error"), **{
                              k: v for k, v in data.items() if k not in {"error", "code"}
                          })
        return _ok(data)
    if value.get("success") is False or value.get("error"):
        return _error(str(value.get("error") or "browser action failed"),
                      str(value.get("code") or "browser_use_error"), **{
                          k: v for k, v in value.items() if k not in {"success", "error", "code"}
                      })
    if value.get("success") is True:
        return {k: v for k, v in value.items() if k != "success"} | {"success": True}
    return _ok(value)


def _ctx():
    from atlas.tools.x2.context import current_context

    return current_context()


def _runtime(runtime: Any = None):
    if runtime is not None:
        return runtime
    from atlas.tools.x2.browser import get_runtime

    return get_runtime()


def _descriptor(runtime: Any = None) -> dict[str, Any]:
    """Describe each surface item truthfully without starting a browser process."""
    from atlas.tools.x2.browser import HermesBrowserBackend, get_browser_settings

    rt = _runtime(runtime)
    backend = getattr(rt, "_backend", None)
    if backend is None and not getattr(rt, "_backend_injected", False):
        backend = HermesBrowserBackend()
    usable = isinstance(backend, HermesBrowserBackend)
    reason = "requires Atlas's agent-browser backend" if not usable else ""

    def item(supported: bool, detail: str = "") -> dict[str, Any]:
        return {"supported": supported, "reason": detail or (
            "implemented by Atlas X2" if supported else "not available in the active Atlas runtime"
        )}

    conditional = item(usable, reason)
    settings = get_browser_settings()
    workspace_available = bool(getattr(_ctx(), "metadata", {}).get("workspace"))
    dialog_available = False
    if usable:
        try:
            import atlas.engine.tools.browser_tool as browser_tool
            from atlas.engine.tools.browser_supervisor import SUPERVISOR_REGISTRY

            from atlas.tools.x2.context import current_context

            session_id = browser_tool._last_session_key(str(current_context().session_id or "default"))
            supervisor = SUPERVISOR_REGISTRY.get(session_id)
            dialog_available = bool(supervisor and supervisor.snapshot().active)
        except (
            ImportError,
            AttributeError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
        ):
            dialog_available = False
    capabilities = {
        "runtime.list": item(True), "runtime.get": item(True),
        "runtime.default": item(True),
        "runtime.select": item(True, "Selects one of Atlas's browser takeover backends and persists it in browser settings."),
        "tabs.list": conditional, "tabs.get": conditional, "tabs.new": conditional,
        "tabs.open": conditional,
        "user.openTab": item(True, "Opens an agent tab in the embedded browser panel with same-origin reuse."),
        "tabs.finalize": item(True, "Marks kept tabs deliverable/handoff and releases claimed user tabs; tabs stay open."),
        "user.openTabs": item(True, "Lists embedded browser-panel tabs that are open and unclaimed."),
        "user.claimTab": item(True, "Claims an embedded browser-panel tab; browser actions then route to it."),
        "tab.goto": item(True), "tab.back": item(True), "tab.stop": item(True), "tab.forward": conditional,
        "tab.reload": conditional, "tab.close": conditional, "tab.url": conditional,
        "tab.title": conditional, "tab.snapshot": item(True), "tab.locator": conditional,
        "tab.press": conditional, "tab.selectOption": conditional, "tab.fill_form": conditional,
        "tab.frames": item(True, "CDP frame tree when a supervisor is active; otherwise same-page iframe metadata."),
        "tab.frame": conditional, "tab.evaluate": item(True, "Uses Atlas browser_console SSRF/evaluation policy."),
        "tab.waitForURL": conditional, "tab.waitForLoadState": conditional,
        "tab.waitForTimeout": conditional, "tab.waitForFunction": item(usable, "Uses Atlas browser evaluation policy."),
        "tab.cua": conditional,
        "tab.cua.click": conditional, "tab.cua.double_click": conditional,
        "tab.cua.move": conditional, "tab.cua.scroll": conditional,
        "tab.cua.drag": conditional, "tab.cua.keypress": item(True), "tab.cua.type": conditional,
        "tab.dom_cua": item(True), "tab.dom_cua.click": item(True),
        "tab.dom_cua.double_click": conditional, "tab.dom_cua.scroll": conditional,
        "tab.dom_cua.keypress": item(True), "tab.dom_cua.type": item(True),
        "tab.screenshot": conditional,
        "tab.screenshot.workspaceArtifact": item(
            workspace_available,
            "Saved under the active workspace artifacts/browser directory." if workspace_available else
            "The active run has no trusted workspace root for a workspace artifact.",
        ),
        "tab.viewportSize": item(True), "tab.setViewportSize": conditional,
        "tab.getJsDialog": item(dialog_available, "An active CDP supervisor is required."),
        "tab.respondJsDialog": item(dialog_available, "An active CDP supervisor is required."),
        "tab.markDeliverable": item(True, "Releases a claimed embedded tab back to its panel; the tab stays open."),
        "tab.markHandoff": item(True, "Routes through Atlas browser_handoff and its user-resolution channel."),
        "turn.screenshot": item(True, "Captures one final screenshot of the active tab when the turn used the browser."),
        "recording.start": item(conditional["supported"], "Starts replayable step capture and, with the agent-browser backend, a real WebM."),
        "recording.status": item(True, "Reports step capture plus any active WebM artifact."),
        "recording.cancel": item(True, "Stops step capture and discards the in-progress WebM."),
        "recording.video": item(usable, "Returns the finalized WebM as a data URL and workspace artifact."),
        "recording.list": item(True, "Lists browser videos on disk, filterable by session."),
        "network": item(False, "Atlas X2 exposes console evaluation but no request/response event collector."),
        "trace": item(False, "Atlas X2 has no Chromium trace recorder or retained trace artifact store."),
        "cpu": item(False, "Atlas X2 has no CDP CPU profiler or profile artifact store."),
        "heap": item(False, "Atlas X2 has no CDP heap profiler or snapshot analysis pipeline."),
        "lighthouse": item(False, "Atlas X2 does not bundle or invoke Lighthouse."),
        "capability.visibility": item(False, "Atlas does not expose an in-app browser pane visibility control."),
        "capability.headless": item(False, "Atlas settings do not expose Browser Use headless launch selection."),
    }
    return {
        "id": _RUNTIME_ID,
        "type": "atlas-x2",
        "selected": True,
        "takeover_mode": settings.get("mode"),
        "backends": _backend_descriptors(settings),
        "capabilities": capabilities,
    }


# Frontend/API backend spellings -> Atlas browser.mode values accepted by
# ``apply_browser_settings``. ``atlas-x2``/``hermes`` mean "the default".
_BACKEND_MODES: dict[str, str] = {
    "auto": "auto", "atlas-x2": "auto", "atlas-x2-hermes": "auto", "hermes": "auto",
    "default": "auto",
    "standalone": "standalone", "builtin": "standalone", "playwright": "standalone",
    "local": "standalone",
    "copied-profile": "copied-profile", "copied_profile": "copied-profile",
    "real-profile": "copied-profile", "real_profile": "copied-profile",
    "live_chrome": "live_chrome", "live-chrome": "live_chrome",
    "cdp": "cdp", "extension": "extension", "http": "standalone",
}


def _backend_descriptors(settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    current = str((settings or {}).get("mode") or "standalone")
    rows = [
        ("atlas-x2", "auto", "Atlas X2 default (follows the configured takeover mode)"),
        ("standalone", "standalone", "Atlas-managed Chromium"),
        ("copied-profile", "copied-profile", "Copy of the user's Chrome/Edge profile"),
        ("live_chrome", "live_chrome", "Attach to the user's running Chrome"),
        ("cdp", "cdp", "Custom CDP endpoint"),
        ("extension", "extension", "Atlas browser extension"),
    ]
    selected_alias = {"auto": "atlas-x2", "standalone": "standalone",
                      "copied-profile": "copied-profile", "live_chrome": "live_chrome",
                      "cdp": "cdp", "extension": "extension"}
    selected = selected_alias.get(current, current)
    return [
        {"id": backend_id, "type": "atlas-browser-backend", "mode": mode,
         "selected": backend_id == selected, "description": detail}
        for backend_id, mode, detail in rows
    ]


def _recording_root() -> Path:
    """Directory for real browser videos; overridable in tests."""
    from atlas.engine.atlas_constants import get_atlas_home

    return get_atlas_home() / "browser_recordings"


def _session_slug(task_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(task_id or "")).strip("-._")
    return (slug or "default")[:48]


def _video_metadata_path(path: Path) -> Path:
    return path.with_suffix(".json")


def _write_video_metadata(path: Path, entry: dict[str, Any]) -> None:
    try:
        _video_metadata_path(path).write_text(
            json.dumps({key: entry.get(key) for key in (
                "recording_id", "session_id", "task_id", "status", "started_at", "stopped_at",
            )}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _video_public(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not entry:
        return None
    path = Path(str(entry.get("path") or ""))
    size = 0
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return {
        "recording_id": entry.get("recording_id"),
        "session_id": entry.get("session_id"),
        "task_id": entry.get("task_id"),
        "status": entry.get("status"),
        "path": str(path) if path else "",
        "size_bytes": size,
        "started_at": entry.get("started_at"),
        "stopped_at": entry.get("stopped_at"),
        "mime_type": "video/webm",
    }


def _video_by_task(task_id: str) -> dict[str, Any] | None:
    with _VIDEO_LOCK:
        recording_id = _VIDEO_BY_TASK.get(task_id)
        return _VIDEO_RECORDINGS.get(recording_id) if recording_id else None


def _video_by_id(recording_id: str) -> dict[str, Any] | None:
    with _VIDEO_LOCK:
        return _VIDEO_RECORDINGS.get(str(recording_id or ""))


async def _start_video_capture(rt: Any, task_id: str, recording_id: str) -> dict[str, Any]:
    """Start agent-browser's real WebM recorder alongside step capture."""
    existing = _video_by_task(task_id)
    if existing and existing.get("status") == "recording":
        return {**(_video_public(existing) or {}), "supported": True, "already_active": True}
    try:
        browser_tool, session_module, session_id = _backend_context(rt, task_id)
    except _Unsupported as exc:
        return {"supported": False, "reason": str(exc), "error": str(exc)}
    except (
        ImportError,
        AttributeError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        KeyError,
    ) as exc:
        return {"supported": False, "reason": f"Atlas X2 browser runtime is unavailable: {exc}",
                "error": str(exc)}

    root = _recording_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"supported": False, "reason": f"Could not create the recording directory: {exc}",
                "error": str(exc)}
    path = root / (
        f"browser_use_{_session_slug(task_id)}_{time.strftime('%Y%m%d_%H%M%S')}_"
        f"{uuid.uuid4().hex[:8]}.webm"
    )
    remote = None
    try:
        remote = session_module.sandbox_screenshot_path(path)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        remote = None
    result = await asyncio.to_thread(
        _cli_call, browser_tool, session_module, session_id,
        "record", ["start", str(remote or path)], action="start browser video recording",
    )
    if not result.get("success"):
        return {"supported": True, "error": str(result.get("error") or "Browser video recording could not start")}

    entry: dict[str, Any] = {
        "recording_id": recording_id,
        "session_id": session_id,
        "task_id": task_id,
        "status": "recording",
        "path": str(path),
        "remote_path": remote,
        "started_at": time.time(),
        "stopped_at": None,
        "started_monotonic": time.monotonic(),
    }
    with _VIDEO_LOCK:
        _VIDEO_RECORDINGS[recording_id] = entry
        _VIDEO_BY_TASK[task_id] = recording_id
    _write_video_metadata(path, entry)
    return {**(_video_public(entry) or {}), "supported": True}


async def _stop_video_capture(rt: Any, task_id: str, *, cancel: bool = False) -> dict[str, Any] | None:
    """Stop the WebM recorder and keep (or delete) the artifact."""
    entry = _video_by_task(task_id)
    if entry is None:
        return None
    try:
        browser_tool, session_module, session_id = _backend_context(rt, entry["task_id"])
        result = await asyncio.to_thread(
            _cli_call, browser_tool, session_module, session_id,
            "record", ["stop"], action="cancel browser video recording" if cancel else "stop browser video recording",
        )
        error = None if result.get("success") else str(result.get("error") or "Browser video recorder did not stop")
    except (*_optional_backend_errors(),) as exc:
        error = str(exc)

    path = Path(str(entry.get("path") or ""))
    remote = entry.get("remote_path")
    if not cancel and not path.is_file() and remote:
        try:
            browser_tool, session_module, session_id = _backend_context(rt, entry["task_id"])
            await asyncio.to_thread(session_module.fetch_sandbox_file, str(remote), path,
                                    max_bytes=_VIDEO_MAX_BYTES)
        except (*_optional_backend_errors(),):
            pass
    if cancel:
        try:
            path.unlink(missing_ok=True)
            _video_metadata_path(path).unlink(missing_ok=True)
        except OSError:
            pass
        entry["status"] = "cancelled"
    else:
        entry["status"] = "available" if path.is_file() and path.stat().st_size > 0 else "missing"
        if path.is_file() and path.stat().st_size > _VIDEO_MAX_BYTES:
            entry["status"] = "too_large"
        if error and entry["status"] != "available":
            entry["error"] = error
    entry["stopped_at"] = time.time()
    entry["duration_ms"] = max(0, int((time.monotonic() - float(entry.get("started_monotonic") or 0)) * 1000))
    with _VIDEO_LOCK:
        _VIDEO_BY_TASK.pop(entry.get("task_id") or "", None)
    if not cancel:
        _write_video_metadata(path, entry)
    return _video_public(entry)


def list_video_recordings(task_id: str = "") -> list[dict[str, Any]]:
    """List finalized WebM artifacts on disk, optionally filtered by session."""
    directory = _recording_root()
    try:
        paths = sorted(directory.glob("*.webm"), key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for path in paths[:500]:
        meta: dict[str, Any] = {}
        try:
            parsed = json.loads(_video_metadata_path(path).read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                meta = parsed
        except (OSError, ValueError, TypeError):
            meta = {}
        if task_id and meta.get("session_id") != task_id and meta.get("task_id") != task_id:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        rows.append({
            "recording_id": str(meta.get("recording_id") or path.stem),
            "session_id": str(meta.get("session_id") or ""),
            "task_id": str(meta.get("task_id") or ""),
            "status": str(meta.get("status") or "available"),
            "name": path.name,
            "path": str(path),
            "size_bytes": stat.st_size,
            "modified_at": stat.st_mtime,
            "mime_type": "video/webm",
        })
    return rows


async def _video_payload(entry: dict[str, Any] | None) -> dict[str, Any]:
    """Return one finalized WebM plus a workspace artifact when a root is active."""
    if not entry:
        return _error("No browser video recording matches this session.", "recording_not_found")
    path = Path(str(entry.get("path") or ""))
    if not path.is_file():
        return _error("The browser video recording file is missing.", "recording_not_found",
                      path=str(path))
    size = path.stat().st_size
    if size <= 0:
        return _error("The browser video recording is empty.", "capability_unavailable")
    if size > _VIDEO_MAX_BYTES:
        return _error(f"Browser video is larger than {_VIDEO_MAX_BYTES} bytes.", "output_too_large",
                      path=str(path), size_bytes=size)
    video_bytes = await asyncio.to_thread(path.read_bytes)
    payload = base64.b64encode(video_bytes).decode("ascii")
    response: dict[str, Any] = {
        "recording_id": entry.get("recording_id"),
        "session_id": entry.get("session_id"),
        "task_id": entry.get("task_id"),
        "mime_type": "video/webm",
        "data_url": f"data:video/webm;base64,{payload}",
        "path": str(path),
        "size_bytes": size,
        "duration_ms": entry.get("duration_ms"),
    }
    try:
        workspace = str(getattr(_ctx(), "metadata", {}).get("workspace") or "").strip()
    except (AttributeError, RuntimeError, TypeError, ValueError):
        workspace = ""
    if workspace:
        relative = f"artifacts/browser/{uuid.uuid4().hex}.webm"
        if workspace.startswith("ssh://"):
            from atlas.ssh import ssh_workspaces

            host, remote_root = ssh_workspaces.parse_workspace(workspace)
            remote_path = ssh_workspaces._remote_path(remote_root, relative)
            connection = await ssh_workspaces._connect(host)
            async with connection.client.start_sftp_client() as sftp:
                await sftp.makedirs(str(PurePosixPath(remote_path).parent), exist_ok=True)
                async with sftp.open(remote_path, "wb") as stream:
                    await stream.write(video_bytes)
        else:
            import atlas.server

            _, artifact_path = atlas.server._workspace_path(workspace, relative)
            await asyncio.to_thread(artifact_path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(artifact_path.write_bytes, video_bytes)
        response.update({"workspace": workspace, "artifact_path": relative})
        try:
            ctx = _ctx()
            await ctx.emit_event("browser.artifact", {
                "workspace": workspace,
                "artifact_path": relative,
                "mime_type": "video/webm",
                "size_bytes": size,
                "run_id": ctx.run_id,
                "session_id": ctx.session_id,
            })
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    return _ok(response)


async def _controlled_tabs(rt: Any, task_id: str) -> list[dict[str, Any]] | None:
    """Controlled agent-browser tabs, or None when that backend is unavailable."""
    try:
        browser_tool, session_module, session_id = _backend_context(rt, task_id)
    except _Unsupported:
        return None
    except (*_optional_backend_errors(),):
        return None
    try:
        result = await asyncio.to_thread(
            _cli_call, browser_tool, session_module, session_id, "tab", ["list"], read=True,
        )
    except (*_optional_backend_errors(),):
        return None
    return _tab_items(result) if result.get("success") else None


def _user_tab(tab_id: str) -> dict[str, Any] | None:
    try:
        from atlas.api import browser_router

        return next((tab for tab in browser_router.list_user_tabs()
                     if str(tab.get("tab_id") or "") == tab_id), None)
    except (ImportError, AttributeError, RuntimeError, OSError, TypeError, ValueError):
        return None


def _normalize_panel_url(url: Any) -> str | None:
    if not isinstance(url, str) or not url or len(url) > 8192:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    return url.strip()


def _wants_user_panel(args: dict[str, Any]) -> bool:
    """Explicit opt-in for the embedded browser panel (production agent path)."""
    for key in ("panel_id", "user_panel_id"):
        if str(args.get(key) or "").strip():
            return True
    for key in ("open_in_panel", "user_panel", "embedded", "panel", "panel_tab"):
        if args.get(key) is True:
            return True
    return str(args.get("target") or args.get("pane") or "").lower() in {
        "user", "panel", "embedded", "browser-panel",
    }


async def _open_user_panel_tab(url: str, args: dict[str, Any]) -> dict[str, Any]:
    """Open an agent tab through the embedded browser panel.

    This is the engine-side caller for ``POST /api/browser/user-tabs/open``:
    both paths share :func:`atlas.api.browser_router.run_agent_open_command`,
    so the panel creates the tab through the main-process host with
    ``source: "agent"`` and the host's same-origin reuse applies.  When no
    panel is mounted the call fails explicitly instead of fabricating a tab.
    """
    try:
        from atlas.api import browser_router
    except (ImportError, AttributeError) as exc:
        return _error(f"Atlas user-tab registry is unavailable: {exc}", "backend_unavailable")
    panel_id = str(args.get("panel_id") or args.get("user_panel_id") or "").strip() or None
    timeout = args.get("timeout_seconds", 25.0)
    try:
        timeout_value = float(timeout)
    except (TypeError, ValueError):
        timeout_value = 25.0
    result = await asyncio.to_thread(
        browser_router.run_agent_open_command,
        url,
        panel_id=panel_id,
        timeout=max(0.1, min(timeout_value, 30.0)),
    )
    if not result.get("success"):
        payload = result.get("result") if isinstance(result.get("result"), dict) else {}
        message = str(result.get("error") or payload.get("error") or "The browser panel could not open the tab")
        code = "panel_unavailable" if "No browser panel" in message else "browser_panel_error"
        return _error(message, code, panel_id=panel_id)
    payload = result.get("result") if isinstance(result.get("result"), dict) else {}
    return _ok({
        **payload,
        "opened": True,
        "pane_owner": "browser-panel",
        "panel_id": panel_id or payload.get("panel_id"),
        "user_panel": True,
    })


def _keep_entries(args: dict[str, Any]) -> list[tuple[str, str]]:
    raw = args.get("keep")
    if isinstance(raw, dict):
        raw = [raw]
    if raw is None:
        raw = args.get("tab_ids") or args.get("tabs") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("keep must be a list of tab ids or {tab_id, status} objects")
    entries: list[tuple[str, str]] = []
    for item in raw[:64]:
        if isinstance(item, str):
            tab_id, status = item, "deliverable"
        elif isinstance(item, dict):
            tab_id = str(item.get("tab_id") or item.get("id") or "").strip()
            status = str(item.get("status") or "deliverable").lower()
        else:
            raise ValueError("each keep entry must be a tab id or an object")
        if not tab_id:
            raise ValueError("each keep entry requires tab_id")
        if status not in {"deliverable", "handoff", "active"}:
            raise ValueError("keep status must be deliverable, handoff, or active")
        entries.append((tab_id, status))
    return entries


async def _finalize_tabs(rt: Any, task_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """ZCode ``tabs.finalize``: mark kept tabs deliverable/handoff, never close them."""
    try:
        entries = _keep_entries(args)
    except ValueError as exc:
        return _error(str(exc), "invalid_arguments")
    if not entries:
        return _ok({"finalized": [], "deliverables": _agent_deliverables()})
    controlled = await _controlled_tabs(rt, task_id)
    controlled_ids = {
        str(tab.get("id") or tab.get("targetId") or tab.get("target_id") or "")
        for tab in (controlled or [])
    }
    finalized: list[dict[str, Any]] = []
    unknown: list[str] = []
    for tab_id, status in entries:
        user_tab = _user_tab(tab_id)
        if user_tab is not None:
            try:
                from atlas.api import browser_router

                if status == "handoff":
                    browser_router.mark_user_tab_handoff(tab_id)
                elif status == "deliverable":
                    browser_router.mark_user_tab_deliverable(
                        tab_id, note=str(args.get("note") or ""),
                    )
                else:
                    browser_router.release_user_tab(tab_id, reason="Agent finalized browser tab")
            except (ValueError, ImportError, AttributeError, RuntimeError, OSError) as exc:
                return _error(f"Could not finalize user tab {tab_id!r}: {exc}", "tab_not_found")
            finalized.append({"tab_id": tab_id, "status": status, "pane_owner": "browser-panel"})
            continue
        if controlled_ids and tab_id not in controlled_ids:
            unknown.append(tab_id)
            continue
        if controlled is None:
            unknown.append(tab_id)
            continue
        if status == "deliverable":
            _AGENT_DELIVERABLES[tab_id] = {
                "tab_id": tab_id, "status": "deliverable",
                "note": str(args.get("note") or "")[:500], "delivered_at": time.time(),
            }
        finalized.append({"tab_id": tab_id, "status": status, "pane_owner": "agent-session"})
    if unknown:
        return _error(f"cannot finalize unknown tab(s): {', '.join(unknown)}",
                      "tab_not_found", unknown=unknown, finalized=finalized)
    return _ok({"finalized": finalized, "deliverables": _agent_deliverables()})


async def _mark_tab_deliverable(rt: Any, task_id: str, tab_id: str,
                                *, note: str = "") -> dict[str, Any]:
    user_tab = _user_tab(tab_id)
    if user_tab is not None:
        try:
            from atlas.api import browser_router

            tab = browser_router.mark_user_tab_deliverable(tab_id, note=note)
        except (ValueError, ImportError, AttributeError, RuntimeError, OSError) as exc:
            return _error(f"Could not mark user tab {tab_id!r} deliverable: {exc}", "tab_not_found")
        return _ok({"tab": tab, "tab_id": tab_id, "lifecycle": "deliverable",
                    "pane_owner": "browser-panel"})
    controlled = await _controlled_tabs(rt, task_id)
    controlled_ids = {
        str(tab.get("id") or tab.get("targetId") or tab.get("target_id") or "")
        for tab in (controlled or [])
    }
    if controlled is None or tab_id not in controlled_ids:
        return _error(f"Controlled or user tab {tab_id!r} was not found.", "tab_not_found")
    _AGENT_DELIVERABLES[tab_id] = {
        "tab_id": tab_id, "status": "deliverable", "note": note[:500],
        "delivered_at": time.time(),
    }
    return _ok({"tab_id": tab_id, "lifecycle": "deliverable", "pane_owner": "agent-session"})


def _agent_deliverables() -> list[dict[str, Any]]:
    try:
        from atlas.api import browser_router

        rows = browser_router.list_deliverables()
    except (ImportError, AttributeError, RuntimeError, OSError, TypeError, ValueError):
        rows = []
    rows.extend(dict(item) for item in _AGENT_DELIVERABLES.values())
    return rows


def _backend_context(runtime: Any, task_id: str):
    """Resolve only the active X2 Atlas session; fail closed for other providers."""
    from atlas.tools.x2.browser import HermesBrowserBackend

    runtime.ensure_configured()
    backend = runtime.acquire_backend()
    if not isinstance(backend, HermesBrowserBackend):
        raise _Unsupported("This Browser Use operation needs Atlas's own agent-browser session.")
    try:
        import atlas.engine.tools.browser_tool as browser_tool
        from atlas.engine.tools import browser_tool_session
    except Exception as exc:  # noqa: BLE001 - optional runtime import
        raise _Unsupported(f"Atlas browser command bridge is unavailable: {exc}") from exc
    if browser_tool._is_camofox_mode():
        raise _Unsupported("This operation is not available with the Camofox browser backend.")
    effective_id = browser_tool._last_session_key(task_id)
    return browser_tool, browser_tool_session, effective_id


class _Unsupported(RuntimeError):
    pass


def _guard(browser_tool: Any, session_id: str, *, read: bool, action: str) -> str | None:
    """Reuse Atlas's current-page SSRF/content-action guard before CLI access."""
    if read:
        return browser_tool._blocked_private_page_content(session_id)
    return browser_tool._blocked_private_page_action(session_id, action)


def _cli_call(browser_tool: Any, session_module: Any, session_id: str, command: str,
              args: list[str] | None = None, *, read: bool = False,
              action: str | None = None, timeout: int | None = None) -> dict[str, Any]:
    blocked = _guard(browser_tool, session_id, read=read, action=action or command)
    if blocked:
        try:
            return json.loads(blocked)
        except (TypeError, ValueError):
            return {"success": False, "error": blocked}
    return session_module._run_browser_command(
        session_id, command, args or [], timeout=timeout,
    )


def _redact(value: Any) -> Any:
    try:
        from atlas.engine.tools.browser_tool_snapshot import _redact_browser_output

        return _redact_browser_output(value)
    except (
        ImportError,
        AttributeError,
        TypeError,
        ValueError,
        RuntimeError,
        OSError,
        KeyError,
    ):  # redaction helper is optional in embedded installs
        return value


def _x2_data(result: dict[str, Any]) -> dict[str, Any]:
    normalized = _as_result(result)
    if normalized.get("success"):
        return normalized
    return normalized


async def _x2_call(runtime: Any, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await runtime.call_tool(tool_name, arguments)
    return _x2_data(result)


def _tab_args(args: dict[str, Any], task_id: str) -> tuple[list[str], str | None]:
    """Build one safe ``find`` command from a semantic locator description."""
    locator = str(args.get("locator") or args.get("by") or ("ref" if args.get("ref") else "")).strip()
    value = str(args.get("value") or args.get("ref") or "")
    if not locator or not value:
        raise ValueError("locator and value are required")
    command_args = [locator, value]
    action = str(args.get("action") or "text").strip().lower()
    if action not in {"click", "fill", "check", "uncheck", "hover", "text", "press", "select"}:
        raise ValueError("locator action must be click, fill, check, uncheck, hover, text, press, or select")
    command_args.append(action)
    if action == "fill" and args.get("text") is not None:
        command_args.append(str(args["text"]))
    if action == "press":
        key = str(args.get("key") or "").strip()
        if not key:
            raise ValueError("locator press requires key")
        command_args.append(key)
    if action == "select":
        values = args.get("values", args.get("value"))
        if isinstance(values, list):
            if len(values) != 1:
                raise ValueError("the active Atlas browser command supports one select value per locator call")
            values = values[0]
        if not str(values or ""):
            raise ValueError("select requires at least one option value")
        command_args.append(str(values))
    if args.get("name") is not None:
        command_args.extend(["--name", str(args["name"])])
    if args.get("exact"):
        command_args.append("--exact")
    return command_args, action


async def _screenshot(browser_tool: Any, session_module: Any, session_id: str,
                      args: dict[str, Any]) -> dict[str, Any]:
    blocked = _guard(browser_tool, session_id, read=True, action="screenshot")
    if blocked:
        try:
            return _error(json.loads(blocked).get("error", "Screenshot blocked"), "policy_denied")
        except (TypeError, ValueError):
            return _error(blocked, "policy_denied")
    try:
        from atlas.engine.atlas_constants import get_atlas_dir

        output_dir = Path(get_atlas_dir("cache/screenshots", "browser_screenshots"))
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / f"atlas-browser-use-{uuid.uuid4().hex}.png"
        remote_path = session_module.sandbox_screenshot_path(path)
        command_args: list[str] = []
        selector = str(args.get("selector") or "").strip()
        if selector:
            command_args.append(selector)
        if args.get("full"):
            command_args.append("--full")
        if args.get("annotate"):
            command_args.append("--annotate")
        command_args.append(str(remote_path or path))
        result = await asyncio.to_thread(
            _cli_call, browser_tool, session_module, session_id,
            "screenshot", command_args, read=True,
        )
        if not result.get("success"):
            return _error(str(result.get("error") or "Browser screenshot failed"))
        if remote_path:
            fetched = session_module.fetch_sandbox_file(
                str((result.get("data") or {}).get("path") or remote_path), path,
                max_bytes=_SCREENSHOT_MAX_BYTES,
            )
            if not fetched:
                return _error("Screenshot was created in the browser sandbox but could not be fetched.",
                              "capability_unavailable")
        if not path.is_file():
            return _error("Browser did not produce a screenshot file.", "capability_unavailable")
        size = path.stat().st_size
        if size <= 0 or size > _SCREENSHOT_MAX_BYTES:
            path.unlink(missing_ok=True)
            return _error(f"Screenshot size must be between 1 byte and {_SCREENSHOT_MAX_BYTES} bytes.",
                          "output_too_large")
        content_type = mimetypes.guess_type(path.name)[0] or "image/png"
        screenshot_bytes = await asyncio.to_thread(path.read_bytes)
        payload = base64.b64encode(screenshot_bytes).decode("ascii")
        response = {"mime_type": content_type, "data_url": f"data:{content_type};base64,{payload}",
                    "path": str(path), "size_bytes": size}
        workspace = str(getattr(_ctx(), "metadata", {}).get("workspace") or "").strip()
        if workspace:
            relative = f"artifacts/browser/{uuid.uuid4().hex}.png"
            if workspace.startswith("ssh://"):
                from atlas.ssh import ssh_workspaces

                host, remote_root = ssh_workspaces.parse_workspace(workspace)
                remote_path = ssh_workspaces._remote_path(remote_root, relative)
                connection = await ssh_workspaces._connect(host)
                async with connection.client.start_sftp_client() as sftp:
                    await sftp.makedirs(str(PurePosixPath(remote_path).parent), exist_ok=True)
                    async with sftp.open(remote_path, "wb") as stream:
                        await stream.write(screenshot_bytes)
            else:
                import atlas.server

                _, artifact_path = atlas.server._workspace_path(workspace, relative)
                await asyncio.to_thread(artifact_path.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(artifact_path.write_bytes, screenshot_bytes)
            response.update({"workspace": workspace, "artifact_path": relative})
            ctx = _ctx()
            await ctx.emit_event("browser.artifact", {
                "workspace": workspace,
                "artifact_path": relative,
                "mime_type": content_type,
                "size_bytes": size,
                "run_id": ctx.run_id,
                "session_id": ctx.session_id,
            })
        return _ok(response)
    except (*_optional_backend_errors(),) as exc:  # optional backend can fail independently
        return _error(f"Browser screenshot unavailable: {exc}", "capability_unavailable")


# ---------------------------------------------------------------------------
# Turn-final browser screenshot (ZCode browser-turn-screenshot parity)
# ---------------------------------------------------------------------------
def _turn_key(task_id: str = "", run_id: str = "", turn_id: str = "") -> str:
    """One stable marker key; the most specific non-empty identity wins."""
    for value in (turn_id, run_id, task_id):
        key = str(value or "").strip()
        if key:
            return key[:200]
    try:
        ctx = _ctx()
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
        ctx = None
    for value in (
        getattr(ctx, "run_id", ""),
        getattr(ctx, "session_id", ""),
        getattr(ctx, "task_id", ""),
    ):
        key = str(value or "").strip()
        if key:
            return key[:200]
    return ""


def mark_browser_turn_activity(task_id: str = "", run_id: str = "", turn_id: str = "") -> bool:
    """Mark that a browser tab was used in the current turn.

    Called for every page-touching Browser Use operation.  Returns False when
    the caller has no turn/session identity (nothing can be keyed safely).
    """
    key = _turn_key(task_id, run_id, turn_id)
    if not key:
        return False
    now = time.time()
    with _TURN_LOCK:
        _TURN_MARKERS[key] = now
        if len(_TURN_MARKERS) > _MAX_TURN_MARKERS:
            for stale, created in sorted(_TURN_MARKERS.items(), key=lambda item: item[1]):
                if len(_TURN_MARKERS) <= _MAX_TURN_MARKERS:
                    break
                if now - created > _TURN_MARKER_TTL_SECONDS or len(_TURN_MARKERS) > _MAX_TURN_MARKERS:
                    _TURN_MARKERS.pop(stale, None)
    return True


def consume_browser_turn_marker(
    task_id: str = "", run_id: str = "", turn_id: str = "",
) -> bool:
    """Consume the current turn's browser marker (True once per used turn)."""
    key = _turn_key(task_id, run_id, turn_id)
    if not key:
        return False
    with _TURN_LOCK:
        created = _TURN_MARKERS.pop(key, None)
    return created is not None and (time.time() - created) <= _TURN_MARKER_TTL_SECONDS


def reset_browser_turn_markers() -> None:
    with _TURN_LOCK:
        _TURN_MARKERS.clear()


def _image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Read PNG/JPEG dimensions without decoding the whole image."""
    if len(raw) >= 24 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        width = int.from_bytes(raw[16:20], "big")
        height = int.from_bytes(raw[20:24], "big")
        return (width, height) if width > 0 and height > 0 else None
    if len(raw) >= 4 and raw[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(raw):
            if raw[index] != 0xFF:
                index += 1
                continue
            marker = raw[index + 1]
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                height = int.from_bytes(raw[index + 5:index + 7], "big")
                width = int.from_bytes(raw[index + 7:index + 9], "big")
                return (width, height) if width > 0 and height > 0 else None
            segment = int.from_bytes(raw[index + 2:index + 4], "big")
            if segment < 2:
                return None
            index += 2 + segment
    return None


def downscale_png_bytes(source: bytes, *, max_bytes: int, max_width: int) -> bytes | None:
    """Best-effort PNG downscale for the image budget; None when unavailable.

    Uses Pillow when installed (the desktop runtime bundles it).  Never raises:
    a missing codec or a corrupt image simply means "keep the original", which
    the caller decides on.
    """
    try:
        from io import BytesIO

        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(source)) as image:
            width, height = image.size
            scale = 1.0
            if max_width > 0 and width > max_width:
                scale = max_width / float(width)
            if max_bytes > 0 and len(source) > max_bytes:
                # Iterate a couple of times; PNG size scales roughly with pixels.
                for _ in range(4):
                    proposed = max(0.2, scale * 0.75)
                    candidate = image.convert("RGB").resize(
                        (max(1, int(width * proposed)), max(1, int(height * proposed))),
                        Image.LANCZOS,
                    )
                    buffer = BytesIO()
                    candidate.save(buffer, format="PNG", optimize=True)
                    payload = buffer.getvalue()
                    if len(payload) <= max_bytes:
                        return payload
                    scale = proposed
                return None
            if scale < 1.0:
                candidate = image.convert("RGB").resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS,
                )
                buffer = BytesIO()
                candidate.save(buffer, format="PNG", optimize=True)
                return buffer.getvalue()
            return source
    except (OSError, ValueError, TypeError):
        return None


async def capture_browser_turn_screenshot(
    *,
    task_id: str = "",
    run_id: str = "",
    turn_id: str = "",
    max_bytes: int = 1_500_000,
    max_width: int = 1600,
    runtime: Any = None,
) -> dict[str, Any]:
    """Append one final screenshot when the turn actually used a browser tab.

    Returns ``skipped=True`` for turns without browser activity, an inactive
    agent-browser backend, or a screenshot failure -- turn completion must never
    be blocked by this best-effort capture.  Real captures return the normal
    screenshot payload plus a bounded ``display`` fact for the turn tail.
    """
    if not consume_browser_turn_marker(task_id=task_id, run_id=run_id, turn_id=turn_id):
        return _ok({"skipped": True, "reason": "No browser tab was used in this turn."})
    try:
        rt = _runtime(runtime)
        browser_tool, session_module, session_id = _backend_context(rt, task_id)
    except _Unsupported as exc:
        return _ok({"skipped": True, "reason": str(exc), "code": "capability_unsupported"})
    except (*_optional_backend_errors(),) as exc:
        return _ok({"skipped": True, "reason": f"Browser backend is unavailable: {exc}",
                    "code": "backend_unavailable"})
    captured = await _screenshot(browser_tool, session_module, session_id, {"full": False})
    if not captured.get("success"):
        return _ok({"skipped": True, "reason": str(captured.get("error") or "Screenshot failed"),
                    "code": str(captured.get("code") or "capability_unavailable")})
    data_url = str(captured.get("data_url") or "")
    encoded = data_url.split(",", 1)[1] if "," in data_url else ""
    payload = b""
    if encoded:
        try:
            payload = base64.b64decode(encoded)
        except (binascii.Error, ValueError):
            payload = b""
    budgeted = None
    if payload:
        dimensions = _image_dimensions(payload) or (0, 0)
        if len(payload) > max_bytes or (max_width > 0 and dimensions[0] > max_width):
            budgeted = await asyncio.to_thread(
                downscale_png_bytes, payload, max_bytes=max_bytes, max_width=max_width,
            )
    if budgeted:
        payload = budgeted
        data_url = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    display = {
        "kind": "browser-turn-screenshot",
        "title": "浏览器最终截图",
        "mime_type": "image/png",
        "size_bytes": len(payload),
        "downscaled": bool(budgeted),
    }
    result = {key: value for key, value in captured.items() if key != "success"}
    result.update({"data_url": data_url or captured.get("data_url", ""), "display": display,
                   "kind": "browser-turn-screenshot"})
    return _ok(result)


async def _browser_use_call_impl(
    operation: str,
    arguments: dict[str, Any] | None = None,
    *,
    runtime: Any = None,
) -> dict[str, Any]:
    """Execute one ZCode Browser Use-style operation using the active Atlas X2 runtime.

    The parent kernel may expose this as one ``browser_use`` function with an
    ``operation`` string and operation-specific ``arguments`` object. Mutating
    operations should be registered as write-capable by that dispatcher.
    """
    op = str(operation or "").strip().lower()
    if op.startswith("browser."):
        op = op[len("browser."):]
    if op == "browsers.open":
        op = "tabs.open"
    if op in {"tab.domsnapshot", "tab.playwright.domsnapshot"}:
        op = "tab.snapshot"
    locator_methods = {
        "tab.getbyrole": "role", "tab.getbytext": "text", "tab.getbylabel": "label",
        "tab.getbyplaceholder": "placeholder", "tab.getbytestid": "testid",
        "tab.getbyalttext": "alt", "tab.getbytitle": "title",
    }
    if op in {"tab.selectoption", "tab.select_option", "tab.select"}:
        op = "tab.locator"
        args_for_locator = dict(arguments or {})
        args_for_locator["action"] = "select"
        args_for_locator["values"] = args_for_locator.get("values", args_for_locator.get("value"))
        arguments = args_for_locator
    elif op in {"tab.press", "tab.locator.press"}:
        op = "tab.locator"
        args_for_locator = dict(arguments or {})
        args_for_locator["action"] = "press"
        arguments = args_for_locator
    if op in locator_methods:
        args_for_locator = dict(arguments or {})
        args_for_locator["locator"] = locator_methods[op]
        if locator_methods[op] == "role":
            args_for_locator["value"] = args_for_locator.get("role", args_for_locator.get("value", ""))
        else:
            args_for_locator["value"] = args_for_locator.get(
                "text", args_for_locator.get("value", ""),
            )
        arguments = args_for_locator
        op = "tab.locator"
    args = dict(arguments or {})
    rt = _runtime(runtime)
    ctx = _ctx()
    task_id = str(args.pop("task_id", None) or ctx.session_id or "default")

    # Production agent -> embedded browser panel path.  `tabs.open` keeps its
    # controlled-session default; an explicit panel target (or the dedicated
    # `user.openTab` operation) routes through the same command the REST
    # `/api/browser/user-tabs/open` endpoint uses.
    user_panel_open = op in {
        "user.opentab", "user.open_tab", "user.open-tab", "user.open",
        "panel.open", "browser.panel.open",
    } or (op == "tabs.open" and _wants_user_panel(args))
    if user_panel_open:
        url = str(args.get("url") or "").strip()
        normalized = _normalize_panel_url(url)
        if normalized is None:
            return _error("tabs.open requires a bounded credential-free HTTP(S) url", "invalid_arguments")
        return await _open_user_panel_tab(normalized, args)

    if op in {"turn.screenshot", "turnscreenshot", "turn.finalscreenshot", "browser.turnscreenshot"}:
        return await capture_browser_turn_screenshot(
            task_id=task_id,
            run_id=str(args.get("run_id") or getattr(ctx, "run_id", "") or ""),
            turn_id=str(args.get("turn_id") or ""),
            max_bytes=int(args.get("max_bytes") or 1_500_000),
            max_width=int(args.get("max_width") or 1600),
            runtime=rt,
        )
    # Remember that this turn touched a tab so the runtime can append one final
    # screenshot when the turn completes. Pure registry/capability ops do not
    # count as browser usage.
    if op.startswith(("tab.", "tabs.", "mouse.", "keyboard.", "scroll.", "page.", "drag.")) \
            or op in {"runtime.select"}:
        mark_browser_turn_activity(
            task_id=task_id,
            run_id=str(getattr(ctx, "run_id", "") or ""),
            turn_id=str(args.get("turn_id") or ""),
        )

    if op in {"runtime.list", "browsers.list"}:
        descriptor = _descriptor(rt)
        return _ok({"runtimes": [descriptor], "backends": descriptor["backends"]})
    if op in {"runtime.get", "runtime.default", "runtime.getforurl", "browsers.get", "browsers.getdefault",
              "browsers.getforurl"}:
        requested = str(args.get("id") or args.get("type") or args.get("backend") or _RUNTIME_ID).strip().lower()
        if requested not in _BACKEND_MODES:
            return _error(f"Browser runtime {requested!r} is not advertised by Atlas.", "runtime_unavailable")
        descriptor = _descriptor(rt)
        selected = next((item for item in descriptor["backends"] if item["id"] == requested), None)
        return _ok({**descriptor, "requested": requested,
                    "selected": bool(selected and selected["selected"]),
                    "backend": selected or {"id": requested, "mode": _BACKEND_MODES[requested]}})
    if op in {"runtime.select", "browsers.select"}:
        requested = str(args.get("id") or args.get("type") or args.get("backend") or "").strip().lower()
        if requested not in _BACKEND_MODES:
            return _error(f"Browser runtime {requested!r} is not advertised by Atlas.", "runtime_unavailable",
                          available=[row["id"] for row in _backend_descriptors()])
        mode = _BACKEND_MODES[requested]
        try:
            from atlas.tools.x2.browser import apply_browser_settings

            settings = await asyncio.to_thread(
                apply_browser_settings, mode=mode,
                cdp_url=str(args.get("cdp_url") or args.get("cdpUrl") or ""),
            )
        except (*_optional_backend_errors(),) as exc:
            return _error(f"Could not select browser backend {requested!r}: {exc}", "invalid_arguments")
        return _ok({
            "selected": requested,
            "mode": settings.get("mode"),
            "descriptor": _descriptor(rt),
            "persistent_selection": True,
        })
    if op in {"capability.get", "capabilities.get"}:
        capability = str(args.get("name") or args.get("capability") or "")
        matrix = _descriptor(rt)["capabilities"]
        key = "capability.visibility" if capability == "visibility" else f"capability.{capability}"
        item = matrix.get(key)
        if item is None:
            return _error(f"Unknown browser capability {capability!r}.", "capability_unknown")
        return _ok({"name": capability, **item}) if item["supported"] else _error(
            item["reason"], "capability_unsupported", name=capability, supported=False,
        )
    if op in {"capability.list", "capabilities.list"}:
        return _ok({"capabilities": _descriptor(rt)["capabilities"]})
    if op in {"capability.set", "capabilities.set", "capability.visibility.set", "capability.headless.set"}:
        name = str(args.get("name") or args.get("capability") or op.removesuffix(".set").split(".")[-1])
        detail = (_descriptor(rt)["capabilities"].get(f"capability.{name}") or {}).get("reason")
        return _error(detail or "Atlas does not expose this browser capability control.",
                      "capability_unsupported", name=name, supported=False)
    if op in {"user.opentabs", "user.open_tabs", "user.open-tabs", "opentabs"}:
        try:
            from atlas.api import browser_router

            tabs = [
                {
                    "tab_id": tab.get("tab_id"),
                    "id": tab.get("tab_id"),
                    "url": tab.get("url"),
                    "title": tab.get("title"),
                    "claimable": not bool(tab.get("agent_claimed")),
                    "agent_claimed": bool(tab.get("agent_claimed")),
                }
                for tab in browser_router.list_user_tabs()
                if str(tab.get("url") or "").strip()
            ]
        except (ImportError, AttributeError, RuntimeError, OSError, TypeError, ValueError) as exc:
            return _error(f"Atlas user-tab registry is unavailable: {exc}", "backend_unavailable")
        return _ok({"tabs": tabs, "user_tabs": tabs})
    if op in {"user.claimtab", "user.claim_tab", "user.claim-tab", "claimtab"}:
        requested = str(args.get("tab_id") or args.get("id") or "").strip()
        if not requested:
            return _error("user.claimTab requires tab_id", "invalid_arguments")
        try:
            from atlas.api import browser_router

            tab = browser_router.claim_user_tab(requested)
        except ValueError as exc:
            message = str(exc)
            code = "tab_already_claimed" if "already claimed" in message else "tab_not_found"
            return _error(message, code, tab_id=requested)
        except (ImportError, AttributeError, RuntimeError, OSError, TypeError) as exc:
            return _error(f"Atlas user-tab registry is unavailable: {exc}", "backend_unavailable")
        return _ok({"tab": tab, "claimed": True})
    if op in {"tabs.finalize", "tabs.finalise"}:
        return await _finalize_tabs(rt, task_id, args)
    if op in {"tab.markdeliverable", "tab.mark_deliverable", "markdeliverable"}:
        requested = str(args.get("tab_id") or args.get("id") or "").strip()
        if not requested:
            return _error("tab.markDeliverable requires tab_id", "invalid_arguments")
        return await _mark_tab_deliverable(rt, task_id, requested, note=str(args.get("note") or ""))

    # Atlas's existing X2 surface owns operations which already have safety,
    # receipt, recording, and panel-sync behavior.
    if op in {"tab.goto", "tab.back", "tab.stop", "tab.snapshot", "tab.evaluate", "tab.markhandoff",
              "tab.mark_handoff", "tab.cua.keypress", "tab.dom_cua.click",
              "tab.dom_cua.keypress", "tab.dom_cua.type",
              "recording.start", "recording.status", "recording.cancel", "recording.stop",
              "recording.video", "recording.list", "recordings.list"}:
        tab_id = str(args.get("tab_id") or args.get("id") or "")
        if tab_id:
            focused = await _focus_tab(rt, task_id, tab_id)
            if not focused["success"]:
                return focused
        if op == "tab.goto":
            url = str(args.get("url") or "")
            if not url:
                return _error("tab.goto requires url", "invalid_arguments")
            navigated = await _x2_call(rt, "browser_navigate", {"url": url, "task_id": task_id})
            if not navigated.get("success"):
                return navigated
            waited = await browser_use_call(
                "tab.waitForLoadState", {"state": "domcontentloaded", "task_id": task_id}, runtime=rt,
            )
            if not waited.get("success"):
                return waited
            return {**navigated, "load_state_waited": "domcontentloaded"}
        if op == "tab.back":
            return await _x2_call(rt, "browser_back", {"task_id": task_id})
        if op == "tab.stop":
            return await _x2_call(rt, "browser_console", {
                "expression": "window.stop()", "task_id": task_id,
            })
        if op == "tab.snapshot":
            return await _x2_call(rt, "browser_snapshot", {"full": bool(args.get("full")), "task_id": task_id})
        if op == "tab.evaluate":
            expression = str(args.get("expression") or "")
            if not expression:
                return _error("tab.evaluate requires expression", "invalid_arguments")
            return await _x2_call(rt, "browser_console", {"expression": expression, "task_id": task_id})
        if op in {"tab.markhandoff", "tab.mark_handoff"}:
            return await _x2_call(rt, "browser_handoff", {
                "reason": str(args.get("reason") or "Browser Use requested a human handoff"),
                "url": str(args.get("url") or ""),
            })
        if op == "tab.cua.keypress" or op == "tab.dom_cua.keypress":
            keys = args.get("keys", args.get("key", ""))
            key = "+".join(str(v) for v in keys) if isinstance(keys, list) else str(keys)
            return await _x2_call(rt, "browser_press", {"key": key, "task_id": task_id})
        if op == "tab.dom_cua.click":
            ref = str(args.get("node_id") or args.get("ref") or "")
            return await _x2_call(rt, "browser_click", {"ref": ref, "task_id": task_id})
        if op == "tab.dom_cua.type":
            ref = str(args.get("node_id") or args.get("ref") or "")
            return await _x2_call(rt, "browser_type", {
                "ref": ref, "text": str(args.get("text") or ""), "task_id": task_id,
            })
        if op == "recording.start":
            doc = rt.start_recording()
            video: dict[str, Any]
            if args.get("video") is False or args.get("steps_only") is True:
                video = {"supported": False, "reason": "video capture was disabled for this recording"}
            else:
                video = await _start_video_capture(rt, task_id, str(doc.get("recording_id") or ""))
            return _ok({"recording_id": doc.get("recording_id"), "status": doc.get("status"),
                        "step_count": len(doc.get("steps") or []), "format": "atlas-steps",
                        "video": video,
                        "video_supported": bool(video.get("supported"))})
        if op == "recording.status":
            recorder = getattr(rt, "recorder", None)
            doc = recorder.doc if recorder is not None else None
            requested_id = str(args.get("recording_id") or "")
            video_entry = (_video_by_id(requested_id) if requested_id else None) or _video_by_task(task_id)
            video = _video_public(video_entry)
            return _ok({"active": bool(recorder and recorder.active),
                        "recording": ({"recording_id": doc.get("recording_id"),
                                       "status": doc.get("status"),
                                       "step_count": len(doc.get("steps") or [])}
                                      if doc else None),
                        "format": "atlas-steps",
                        "video": video,
                        "video_supported": bool(video and video.get("status") != "unsupported"),
                        **({} if video else {"reason": "No WebM capture is active for this session."})})
        if op == "recording.stop":
            video = await _stop_video_capture(rt, task_id, cancel=False)
            doc = rt.stop_recording()
            if doc is None and video is None:
                return _error("There is no active Atlas browser recording.", "recording_not_active")
            if doc is not None:
                doc["status"] = "stopped"
                try:
                    rt.recordings.save(doc)
                except (AttributeError, TypeError, ValueError):
                    pass
            return _ok({"recording_id": (doc or {}).get("recording_id"),
                        "status": "stopped",
                        "step_count": len((doc or {}).get("steps") or []),
                        "format": "atlas-steps", "video": video})
        if op == "recording.video":
            requested_id = str(args.get("recording_id") or "")
            entry = (_video_by_id(requested_id) if requested_id else None) or _video_by_task(task_id)
            if entry is not None and entry.get("status") == "recording":
                await _stop_video_capture(rt, str(entry.get("task_id") or task_id), cancel=False)
                entry = _video_by_id(str(entry.get("recording_id") or "")) or entry
                doc = rt.stop_recording()
                if doc is not None:
                    doc["status"] = "stopped"
                    try:
                        rt.recordings.save(doc)
                    except (AttributeError, TypeError, ValueError):
                        pass
            return await _video_payload(entry)
        if op in {"recording.list", "recordings.list"}:
            session = str(args.get("session_id") or args.get("task_id") or "")
            return _ok({"recordings": list_video_recordings(session), "session_id": session})
        # recording.cancel: discard the in-progress video and step recording.
        video = await _stop_video_capture(rt, task_id, cancel=True)
        doc = rt.stop_recording()
        if doc is None and video is None:
            return _error("There is no active Atlas browser recording.", "recording_not_active")
        if doc is not None:
            doc["status"] = "cancelled"
            try:
                rt.recordings.save(doc)
            except (AttributeError, TypeError, ValueError):
                pass
        return _ok({"recording_id": (doc or {}).get("recording_id"),
                    "status": "cancelled",
                    "step_count": len((doc or {}).get("steps") or []),
                    "format": "atlas-steps", "video": video})

    if op in {"tabs.list", "tabs.get", "tabs.new", "tabs.open", "tab.url", "tab.title",
              "tab.forward", "tab.reload", "tab.close", "tab.locator", "tab.frames", "tab.frame",
              "tab.fill_form",
              "tab.waitforurl", "tab.wait_for_url", "tab.waitforloadstate", "tab.wait_for_load_state",
              "tab.waitfortimeout", "tab.wait_for_timeout", "tab.waitforfunction", "tab.wait_for_function",
              "tab.cua.click", "tab.cua.double_click", "tab.cua.move", "tab.cua.scroll", "tab.cua.drag",
              "tab.cua.type", "tab.dom_cua.double_click", "tab.dom_cua.scroll", "tab.screenshot",
              "tab.viewportsize", "tab.viewport_size", "tab.setviewportsize", "tab.set_viewport_size",
              "tab.getjsdialog", "tab.get_js_dialog", "tab.respondjsdialog", "tab.respond_js_dialog"}:
        try:
            browser_tool, session_module, session_id = _backend_context(rt, task_id)
        except _Unsupported as exc:
            return _error(str(exc), "capability_unsupported")
        except (
            ImportError,
            AttributeError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
        ) as exc:
            return _error(f"Atlas X2 browser runtime is unavailable: {exc}", "backend_unavailable")

        tab_id = str(args.get("tab_id") or args.get("id") or "").strip()
        if op in {"tabs.list", "tabs.get", "tabs.new", "tabs.open"}:
            if op == "tabs.new":
                label = str(args.get("label") or "").strip()
                command_args = ["new"]
                if label:
                    command_args.extend(["--label", label])
                result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                                 "tab", command_args, action="open a browser tab")
                if not result.get("success"):
                    return _error(str(result.get("error") or "Could not create browser tab"))
                if args.get("url"):
                    nav = await _x2_call(rt, "browser_navigate", {"url": str(args["url"]), "task_id": task_id})
                    if not nav.get("success"):
                        return nav
                    waited = await browser_use_call(
                        "tab.waitForLoadState", {"state": "domcontentloaded", "task_id": task_id}, runtime=rt,
                    )
                    if not waited.get("success"):
                        return waited
                    return {**nav, "load_state_waited": "domcontentloaded"}
                return _ok(result.get("data") if isinstance(result.get("data"), dict) else {"tab": result.get("data")})
            if op == "tabs.open":
                url = str(args.get("url") or "")
                if not url:
                    return _error("tabs.open requires url", "invalid_arguments")
                if args.get("reuse_tab", True):
                    tabs_result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                                          "tab", ["list"], read=True)
                    tabs = _tab_items(tabs_result)
                    host = _url_host(url)
                    same_site = next((tab for tab in tabs if host and _url_host(str(tab.get("url") or "")) == host), None)
                    if same_site:
                        focused = await _focus_tab(rt, task_id, str(same_site.get("id") or same_site.get("targetId") or ""))
                        if not focused["success"]:
                            return focused
                        return await _x2_call(rt, "browser_navigate", {"url": url, "task_id": task_id})
                created = await browser_use_call("tabs.new", {"url": "", "task_id": task_id}, runtime=rt)
                if not created.get("success"):
                    return created
                return await _x2_call(rt, "browser_navigate", {"url": url, "task_id": task_id})
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "tab", ["list"], read=True)
            if not result.get("success"):
                return _error(str(result.get("error") or "Could not list browser tabs"))
            tabs = _tab_items(result)
            if op == "tabs.get":
                requested = tab_id
                if not requested:
                    return _error("tabs.get requires id", "invalid_arguments")
                match = next((tab for tab in tabs if requested in {
                    str(tab.get("id") or ""), str(tab.get("targetId") or ""), str(tab.get("target_id") or "")
                }), None)
                if match is None:
                    return _error(f"Controlled tab {requested!r} was not found.", "tab_not_found")
                focused = await _focus_tab(rt, task_id, requested)
                return _ok(match) if focused["success"] else focused
            return _ok({"tabs": tabs, "scope": "atlas-controlled-session", "user_tabs_included": False})

        if op in {"tab.screenshot"}:
            return await _screenshot(browser_tool, session_module, session_id, args)

        # A target id is accepted by agent-browser. Keep every operation bound to
        # the selected Atlas session and explicitly focus only a supplied id.
        if tab_id and op not in {"tab.close", "tab.getjsdialog", "tab.get_js_dialog",
                                 "tab.respondjsdialog", "tab.respond_js_dialog"}:
            focused = await _focus_tab(rt, task_id, tab_id)
            if not focused["success"]:
                return focused

        if op in {"tab.url", "tab.title"}:
            prop = "url" if op == "tab.url" else "title"
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "get", [prop], read=True)
            if not result.get("success"):
                return _error(str(result.get("error") or f"Could not read tab {prop}"))
            data = result.get("data")
            value = data.get("result", data.get(prop, "")) if isinstance(data, dict) else data
            return _ok({prop: _redact(value)})
        if op in {"tab.forward", "tab.reload", "tab.close"}:
            command = {"tab.forward": "forward", "tab.reload": "reload", "tab.close": "tab"}[op]
            command_args = ["close", tab_id] if op == "tab.close" and tab_id else (["close"] if op == "tab.close" else [])
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             command, command_args, action=op.removeprefix("tab."))
            if not result.get("success"):
                return _error(str(result.get("error") or f"{op} failed"))
            return _ok(result.get("data") if isinstance(result.get("data"), dict) else {"result": result.get("data")})
        if op == "tab.locator":
            try:
                command_args, locator_action = _tab_args(args, task_id)
            except ValueError as exc:
                return _error(str(exc), "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "find", command_args, read=locator_action == "text",
                                             action=locator_action)
            if not result.get("success"):
                return _error(str(result.get("error") or "Locator operation failed"))
            return _ok(_redact(result.get("data")))
        if op == "tab.fill_form":
            fields = args.get("fields")
            if not isinstance(fields, list) or not fields or len(fields) > 100:
                return _error("fill_form requires 1–100 fields", "invalid_arguments")
            results: list[dict[str, Any]] = []
            for index, field in enumerate(fields):
                if not isinstance(field, dict) or not str(field.get("ref") or "").strip():
                    return _error(f"fill_form field {index} requires ref", "invalid_arguments",
                                  completed=results)
                kind = str(field.get("type") or "text").lower()
                operation = {"text": "fill", "select": "select", "check": "check"}.get(kind)
                if operation is None:
                    return _error(f"fill_form field {index} has unsupported type {kind!r}",
                                  "invalid_arguments", completed=results)
                field_args = {"locator": "ref", "value": field["ref"], "action": operation}
                if kind == "text":
                    if "value" not in field:
                        return _error(f"fill_form field {index} requires value", "invalid_arguments",
                                      completed=results)
                    field_args["text"] = str(field["value"])
                elif kind == "select":
                    values = field.get("values")
                    if not isinstance(values, list) or not values:
                        return _error(f"fill_form field {index} requires non-empty values", "invalid_arguments",
                                      completed=results)
                    field_args["action"] = "select"
                    field_args["values"] = values
                elif kind == "check":
                    if not isinstance(field.get("checked"), bool):
                        return _error(f"fill_form field {index} requires boolean checked", "invalid_arguments",
                                      completed=results)
                    field_args["action"] = "check" if field["checked"] else "uncheck"
                try:
                    command_args, locator_action = _tab_args(field_args, task_id)
                except ValueError as exc:
                    return _error(str(exc), "invalid_arguments", completed=results)
                result = await asyncio.to_thread(
                    _cli_call, browser_tool, session_module, session_id, "find", command_args,
                    read=False, action=locator_action,
                )
                if not result.get("success"):
                    return _error(str(result.get("error") or f"fill_form field {index} failed"),
                                  "form_fill_failed", completed=results, failed_index=index)
                results.append({"ref": field["ref"], "type": kind,
                                "result": _redact(result.get("data"))})
            return _ok({"fields": results, "completed": len(results)})
        if op == "tab.frames":
            try:
                from atlas.engine.tools.browser_supervisor import SUPERVISOR_REGISTRY

                supervisor = SUPERVISOR_REGISTRY.get(session_id)
                snapshot = supervisor.snapshot() if supervisor is not None else None
                if snapshot is not None and snapshot.active:
                    return _ok({"frames": _redact(snapshot.to_dict().get("frame_tree") or {}),
                                "source": "cdp-supervisor"})
            except (
                ImportError,
                AttributeError,
                RuntimeError,
                TypeError,
                ValueError,
                KeyError,
                OSError,
            ):
                pass
            expr = "JSON.stringify(Array.from(document.querySelectorAll('iframe,frame')).map((f,i)=>({index:i,name:f.name||'',id:f.id||'',src:f.src||'',title:f.title||''})))"
            result = await _x2_call(rt, "browser_console", {"expression": expr, "task_id": task_id})
            if not result["success"]:
                return result
            raw = result.get("result") or result.get("data") or "[]"
            try:
                frames = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                frames = []
            return _ok({"frames": _redact(frames), "source": "same-page-frame-elements",
                        "limitation": "This fallback does not expose cross-process CDP frame routing."})
        if op == "tab.frame":
            selector = str(args.get("selector") or "main").strip()
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "frame", [selector], action="switch browser frame")
            if not result.get("success"):
                return _error(str(result.get("error") or "Could not switch frame"))
            return _ok(result.get("data") if isinstance(result.get("data"), dict) else {"frame": selector})
        if op in {"tab.waitforurl", "tab.wait_for_url"}:
            pattern = str(args.get("url") or args.get("pattern") or "")
            if not pattern:
                return _error("waitForURL requires url or pattern", "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "wait", ["--url", pattern], read=True, timeout=4)
            return _ok(result.get("data") or {"url_pattern": pattern}) if result.get("success") else _error(
                str(result.get("error") or "URL wait failed"), "wait_failed")
        if op in {"tab.waitforloadstate", "tab.wait_for_load_state"}:
            state = str(args.get("state") or "domcontentloaded").lower()
            if state not in {"load", "domcontentloaded", "networkidle"}:
                return _error("state must be load, domcontentloaded, or networkidle", "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "wait", ["--load", state], read=True, timeout=4)
            return _ok(result.get("data") or {"state": state}) if result.get("success") else _error(
                str(result.get("error") or "Load-state wait failed"), "wait_failed")
        if op in {"tab.waitfortimeout", "tab.wait_for_timeout"}:
            try:
                milliseconds = int(args.get("timeout_ms", args.get("milliseconds", 0)))
            except (TypeError, ValueError):
                return _error("timeout_ms must be an integer", "invalid_arguments")
            if milliseconds < 0 or milliseconds > _WAIT_CAP_MS:
                return _error(f"timeout_ms must be between 0 and {_WAIT_CAP_MS}", "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "wait", [str(milliseconds)], read=True,
                                             timeout=max(4, milliseconds // 1000 + 3))
            return _ok({"waited_ms": milliseconds}) if result.get("success") else _error(
                str(result.get("error") or "Timeout wait failed"), "wait_failed")
        if op in {"tab.waitforfunction", "tab.wait_for_function"}:
            expression = str(args.get("expression") or "")
            if not expression:
                return _error("waitForFunction requires expression", "invalid_arguments")
            try:
                import atlas.engine.tools.browser_tool_eval_policy as eval_policy

                policy_error = eval_policy._enforce_browser_eval_policy(expression)
                if policy_error:
                    return _error(policy_error, "policy_denied")
            except (
                ImportError,
                AttributeError,
                RuntimeError,
                TypeError,
                ValueError,
                KeyError,
                OSError,
            ) as exc:
                return _error(f"Browser evaluation policy unavailable: {exc}", "policy_unavailable")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "wait", ["--fn", expression], read=True, timeout=4)
            return _ok({"matched": True}) if result.get("success") else _error(
                str(result.get("error") or "Function wait failed"), "wait_failed")
        if op in {"tab.viewportsize", "tab.viewport_size"}:
            result = await _x2_call(rt, "browser_console", {
                "expression": "JSON.stringify({width:window.innerWidth,height:window.innerHeight})",
                "task_id": task_id,
            })
            if not result["success"]:
                return result
            value = result.get("result") or result.get("data") or "{}"
            try:
                viewport = json.loads(value) if isinstance(value, str) else value
            except (TypeError, ValueError):
                viewport = {}
            return _ok({"viewport": viewport})
        if op in {"tab.setviewportsize", "tab.set_viewport_size"}:
            try:
                width, height = int(args.get("width")), int(args.get("height"))
            except (TypeError, ValueError):
                return _error("width and height must be integers", "invalid_arguments")
            if not (_VIEWPORT_MIN <= width <= _VIEWPORT_MAX_WIDTH
                    and _VIEWPORT_MIN <= height <= _VIEWPORT_MAX_HEIGHT):
                return _error("viewport must be width 320–3840 and height 320–2160", "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "set", ["viewport", str(width), str(height)],
                                             action="resize browser viewport")
            return _ok({"width": width, "height": height}) if result.get("success") else _error(
                str(result.get("error") or "Could not resize viewport"))
        if op in {"tab.getjsdialog", "tab.get_js_dialog", "tab.respondjsdialog", "tab.respond_js_dialog"}:
            try:
                from atlas.engine.tools.browser_supervisor import SUPERVISOR_REGISTRY

                supervisor = SUPERVISOR_REGISTRY.get(session_id)
            except (ImportError, AttributeError, RuntimeError, TypeError, ValueError, KeyError):
                supervisor = None
            if supervisor is None or not supervisor.snapshot().active:
                return _error("No active CDP dialog supervisor is available for this session.",
                              "capability_unsupported")
            if op in {"tab.getjsdialog", "tab.get_js_dialog"}:
                dialogs = [dialog.to_dict() for dialog in supervisor.snapshot().pending_dialogs]
                return _ok({"dialog": _redact(dialogs[0]) if dialogs else None, "pending": len(dialogs)})
            action = str(args.get("action") or "").lower()
            if action not in {"accept", "dismiss"}:
                return _error("action must be accept or dismiss", "invalid_arguments")
            response = supervisor.respond_to_dialog(
                action, prompt_text=str(args.get("prompt_text") or ""),
                dialog_id=str(args.get("dialog_id") or "") or None,
            )
            return _ok(_redact(response)) if response.get("ok") else _error(
                str(response.get("error") or "Dialog response failed"), "dialog_response_failed")

        # Remaining low-level operations share the session-specific command bridge.
        if op == "tab.cua.move":
            x, y = _xy(args)
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "mouse", ["move", str(x), str(y)],
                                             action="move browser pointer")
        elif op in {"tab.cua.click", "tab.cua.double_click"}:
            x, y = _xy(args)
            result = await asyncio.to_thread(_coordinate_click, browser_tool, session_module,
                                             session_id, x, y,
                                             double=op.endswith("double_click"))
        elif op == "tab.cua.scroll":
            x, y = _xy(args, allow_missing=True)
            scroll_x, scroll_y = int(args.get("scroll_x", args.get("delta_x", 0))), int(
                args.get("scroll_y", args.get("delta_y", 0)))
            if x is not None and y is not None:
                moved = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                                "mouse", ["move", str(x), str(y)], action="position browser pointer")
                if not moved.get("success"):
                    return _error(str(moved.get("error") or "Could not position pointer"))
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "mouse", ["wheel", str(scroll_y), str(scroll_x)],
                                             action="scroll browser viewport")
        elif op == "tab.cua.drag":
            path = args.get("path")
            if not isinstance(path, list) or len(path) < 2 or len(path) > 64:
                return _error("drag path must contain 2–64 viewport points", "invalid_arguments")
            if args.get("keys"):
                return _error("Modifier-key drag is unsupported by the installed Atlas browser command API.",
                              "capability_unsupported")
            result = await asyncio.to_thread(_coordinate_drag, browser_tool, session_module, session_id, path)
        elif op == "tab.cua.type":
            text = str(args.get("text") or "")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "keyboard", ["type", text], action="type into browser page")
        elif op == "tab.dom_cua.double_click":
            ref = str(args.get("node_id") or args.get("ref") or "")
            if not ref:
                return _error("node_id is required", "invalid_arguments")
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "dblclick", [ref if ref.startswith("@") else f"@{ref}"],
                                             action="double click browser element")
        elif op == "tab.dom_cua.scroll":
            ref = str(args.get("node_id") or args.get("ref") or "").strip()
            delta = int(args.get("y", args.get("delta_y", 500)))
            if ref:
                visible = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                                  "scrollintoview", [ref if ref.startswith("@") else f"@{ref}"],
                                                  action="scroll browser element into view")
                if not visible.get("success"):
                    return _error(str(visible.get("error") or "Could not reveal scroll target"))
            direction = "down" if delta >= 0 else "up"
            result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                             "scroll", [direction, str(max(1, abs(delta)))],
                                             action="scroll browser page")
        else:  # tab operation aliases
            return _error(f"Unsupported Browser Use operation {op!r}.", "capability_unsupported")

        if not result.get("success"):
            return _error(str(result.get("error") or f"{op} failed"))
        return _ok(_redact(result.get("data")) if isinstance(result.get("data"), dict)
                   else {"result": _redact(result.get("data"))})
async def browser_use_call(
    operation: str,
    arguments: dict[str, Any] | None = None,
    *,
    runtime: Any = None,
) -> dict[str, Any]:
    """Structured public boundary for one Browser Use-compatible operation."""
    try:
        return await _browser_use_call_impl(operation, arguments, runtime=runtime)
    except _Unsupported as exc:
        return _error(str(exc), "capability_unsupported")
    except (TypeError, ValueError) as exc:
        return _error(str(exc), "invalid_arguments")
    except (*_optional_backend_errors(),) as exc:  # optional browser backends fail independently
        log.exception("browser_use_compat operation failed", extra={"operation": operation})
        return _error(f"Browser Use operation failed: {exc}", "browser_use_error")


async def _focus_tab(runtime: Any, task_id: str, tab_id: str) -> dict[str, Any]:
    try:
        browser_tool, session_module, session_id = _backend_context(runtime, task_id)
        result = await asyncio.to_thread(_cli_call, browser_tool, session_module, session_id,
                                         "tab", [tab_id], action="focus browser tab")
        if not result.get("success"):
            return _error(str(result.get("error") or f"Could not focus tab {tab_id!r}"), "tab_not_found")
        return _ok(result.get("data") if isinstance(result.get("data"), dict) else {"tab_id": tab_id})
    except _Unsupported as exc:
        return _error(str(exc), "capability_unsupported")
    except (
        ImportError,
        AttributeError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        KeyError,
    ) as exc:
        return _error(f"Could not focus browser tab: {exc}", "backend_unavailable")


def _tab_items(result: dict[str, Any]) -> list[dict[str, Any]]:
    data = result.get("data")
    if isinstance(data, dict):
        entries = data.get("tabs") or data.get("items") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    return [_redact(item) for item in entries if isinstance(item, dict)]


def _url_host(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""


def _xy(args: dict[str, Any], *, allow_missing: bool = False) -> tuple[int | None, int | None]:
    if allow_missing and args.get("x") is None and args.get("y") is None:
        return None, None
    try:
        x, y = int(args.get("x")), int(args.get("y"))
    except (TypeError, ValueError) as exc:
        raise ValueError("x and y must be integer CSS viewport coordinates") from exc
    if x < 0 or y < 0:
        raise ValueError("x and y must be non-negative CSS viewport coordinates")
    return x, y


def _coordinate_click(browser_tool: Any, session_module: Any, session_id: str,
                      x: int, y: int, *, double: bool = False) -> dict[str, Any]:
    for command, argv in (("mouse", ["move", str(x), str(y)]),
                          ("mouse", ["down", "left"]), ("mouse", ["up", "left"])):
        result = _cli_call(browser_tool, session_module, session_id, command, argv,
                           action="click browser viewport coordinates")
        if not result.get("success"):
            return result
    if double:
        time.sleep(0.05)
        for command, argv in (("mouse", ["down", "left"]), ("mouse", ["up", "left"])):
            result = _cli_call(browser_tool, session_module, session_id, command, argv,
                               action="double-click browser viewport coordinates")
            if not result.get("success"):
                return result
    return {"success": True, "data": {"x": x, "y": y, "double": double}}


def _coordinate_drag(browser_tool: Any, session_module: Any, session_id: str,
                     path: list[Any]) -> dict[str, Any]:
    points: list[tuple[int, int]] = []
    for point in path:
        if isinstance(point, dict):
            x, y = _xy(point)
        elif isinstance(point, (list, tuple)) and len(point) == 2:
            x, y = _xy({"x": point[0], "y": point[1]})
        else:
            raise ValueError("each drag point must be {x,y} or [x,y]")
        points.append((int(x), int(y)))
    first = points[0]
    result = _cli_call(browser_tool, session_module, session_id, "mouse",
                       ["move", str(first[0]), str(first[1])], action="start browser drag")
    if not result.get("success"):
        return result
    result = _cli_call(browser_tool, session_module, session_id, "mouse", ["down", "left"],
                       action="start browser drag")
    if not result.get("success"):
        return result
    for x, y in points[1:]:
        result = _cli_call(browser_tool, session_module, session_id, "mouse",
                           ["move", str(x), str(y)], action="drag browser pointer")
        if not result.get("success"):
            _cli_call(browser_tool, session_module, session_id, "mouse", ["up", "left"],
                      action="release browser pointer")
            return result
    return _cli_call(browser_tool, session_module, session_id, "mouse", ["up", "left"],
                     action="finish browser drag")


__all__ = ["browser_use_call"]
