"""HTTP surface for the terminal PTY bridge (``/api/terminal-pty``) and Jobs attach.

Transport choice: **HTTP + long-poll**, not WebSocket.  The desktop panel can
drive it with plain ``fetch`` and no socket lifecycle, and every operation is
individually retryable.  Output is addressed by an absolute character offset,
so a panel that reconnects simply asks for ``after=<last offset>`` and the
server replays from its bounded ring (``reset`` is set when that offset was
already evicted) — this is the disconnect/reconnect buffer.

Mounted by the composition root; nothing here mutates ``application.py`` or
``app_services.py``.  Call :func:`install_terminal_pty_lifecycle` after mounting
so the app-owned manager is bound; ``application.app_lifespan`` closes it in its
``finally`` block.  Registering ``on_event("shutdown")`` here looked like a
teardown but never ran: FastAPI's router skips those handlers whenever the app
has a lifespan.

The Jobs endpoints read the Wave 6 ``JobEngine`` (the only real background-job
store in the backend; there is no pre-existing ``/api/jobs`` router).  They
expose list/output/cancel and a one-click cancel delegates to
``JobEngine.cancel``, which runs the process-tree kill itself.
"""

from __future__ import annotations

from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.tools.terminal_pty import (
    TerminalPtyError,
    TerminalPtyLimitError,
    TerminalPtyManager,
    TerminalPtySessionClosedError,
    TerminalPtySessionNotFoundError,
    get_default_manager,
)

log = structlog.get_logger(__name__)

router = APIRouter()


def _manager(request: Request) -> TerminalPtyManager:
    # Prefer the per-app manager the composition root installed on the shared
    # services object. Never mutate app.state here: the cross-test pollution
    # guard snapshots app.state keys, and a lazily added key fails every test
    # that happens to touch a terminal route on the shared app.
    services = getattr(request.app.state, "services", None)
    manager = getattr(services, "terminal_pty_manager", None)
    if not isinstance(manager, TerminalPtyManager):
        manager = getattr(request.app.state, "terminal_pty_manager", None)
    if not isinstance(manager, TerminalPtyManager):
        manager = get_default_manager()
    return manager


def install_terminal_pty_lifecycle(app: Any) -> TerminalPtyManager:
    """Create the app-owned manager; the app lifespan reaps its trees on shutdown."""
    manager = TerminalPtyManager()
    services = getattr(app.state, "services", None)
    if services is not None:
        # AppServices is the app-owned bag already; keeping the manager there
        # preserves per-app isolation without growing app.state.
        services.terminal_pty_manager = manager
    else:
        app.state.terminal_pty_manager = manager
    # Do NOT register ``app.on_event("shutdown")``. FastAPI 0.133 has no
    # ``add_event_handler`` and the fallback ``on_event`` handler is dead under a
    # lifespan, so this used to leave every PTY process tree running. The
    # composition root's ``app_lifespan`` finally block awaits ``close_all``.
    return manager


def _server() -> Any:
    import atlas.server

    return atlas.server


def _service(name: str, services: AppServices) -> Any:
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, TerminalPtySessionNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, TerminalPtySessionClosedError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, TerminalPtyLimitError):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, TerminalPtyError):
        return HTTPException(status_code=400, detail=str(exc))
    log.exception("terminal_pty.request_failed")
    return HTTPException(status_code=500, detail="terminal bridge failed")


class CreateSessionBody(BaseModel):
    # ``cwd`` is either a local directory or an ``ssh://alias/absolute/path``
    # workspace; the latter starts the local OpenSSH client with that remote cwd.
    cwd: str
    shell: str | None = "powershell"
    cols: int = 80
    rows: int = 24


class InputBody(BaseModel):
    data: str


class ResizeBody(BaseModel):
    cols: int
    rows: int


@router.get("/api/terminal-pty/capability")
async def terminal_pty_capability(request: Request) -> dict[str, Any]:
    manager = _manager(request)
    return {"capability": manager.capability(), "sessions": len(manager.list_sessions())}


@router.post("/api/terminal-pty/sessions")
async def create_terminal_session(request: Request, body: CreateSessionBody) -> dict[str, Any]:
    manager = _manager(request)
    try:
        return await manager.create_session(
            cwd=body.cwd, shell=body.shell, cols=body.cols, rows=body.rows,
        )
    except Exception as exc:  # noqa: BLE001 - typed errors map below
        raise _http_error(exc) from exc


@router.get("/api/terminal-pty/sessions")
async def list_terminal_sessions(request: Request) -> dict[str, Any]:
    manager = _manager(request)
    return {"sessions": manager.list_sessions(), "capability": manager.capability()}


@router.get("/api/terminal-pty/sessions/{session_id}")
async def terminal_session_detail(request: Request, session_id: str) -> dict[str, Any]:
    try:
        return _manager(request).summary(session_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.post("/api/terminal-pty/sessions/{session_id}/input")
async def write_terminal_input(
    request: Request, session_id: str, body: InputBody,
) -> dict[str, Any]:
    try:
        return await _manager(request).write(session_id, body.data)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.post("/api/terminal-pty/sessions/{session_id}/resize")
async def resize_terminal(
    request: Request, session_id: str, body: ResizeBody,
) -> dict[str, Any]:
    try:
        return await _manager(request).resize(session_id, body.cols, body.rows)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.get("/api/terminal-pty/sessions/{session_id}/output")
async def read_terminal_output(
    request: Request,
    session_id: str,
    after: int = Query(0, ge=0),
    wait_ms: int = Query(0, ge=0, le=5000),
) -> dict[str, Any]:
    try:
        return await _manager(request).read(session_id, after, wait_ms)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.delete("/api/terminal-pty/sessions/{session_id}")
async def terminate_terminal_session(
    request: Request, session_id: str,
) -> dict[str, Any]:
    """Terminate the session's whole process tree; ``orphaned`` should be empty."""
    try:
        return await _manager(request).terminate(session_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


# -- Jobs attach (Wave 6 JobEngine; there is no other /api/jobs surface) -----


class _JobsUnavailableError(RuntimeError):
    pass


def _job_engine(services: AppServices) -> Any:
    engine = _service("job_engine", services)
    if engine is None:
        raise _JobsUnavailableError("JobEngine is not wired in this process")
    return engine


def _job_error(exc: Exception) -> HTTPException:
    if isinstance(exc, _JobsUnavailableError):
        return HTTPException(status_code=503, detail=str(exc))
    from atlas.jobs.engine import JobEngineError, JobNotFoundError

    if isinstance(exc, JobNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, JobEngineError):
        return HTTPException(status_code=409, detail=str(exc))
    log.exception("terminal_pty.jobs_failed")
    return HTTPException(status_code=500, detail="job engine failed")


def _job_payload(view: Any) -> dict[str, Any]:
    data = view.to_dict()
    data["attachable"] = True
    # Stable UI labels: the ledger label may be empty for argv-only jobs.
    data["title"] = data.get("label") or f"{data.get('kind', 'job')} {data.get('id', '')}"
    return data


@router.get("/api/terminal-pty/jobs")
async def list_attachable_jobs(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    try:
        engine = _job_engine(services)
        jobs = [_job_payload(view) for view in engine.list()]
        jobs.sort(key=lambda item: (
            item["state"] not in {"queued", "running"}, item["submitted_at"],
        ))
        return {"available": True, "jobs": jobs}
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, _JobsUnavailableError):
            return {"available": False, "jobs": [], "reason": str(exc)}
        raise _job_error(exc) from exc


@router.get("/api/terminal-pty/jobs/{job_id}/output")
async def job_output(
    services: Annotated[AppServices, Depends(get_app_services)], job_id: str,
) -> dict[str, Any]:
    try:
        output = _job_engine(services).output(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _job_error(exc) from exc
    payload = output.to_dict()
    payload["truncated"] = {
        "stdout": payload["stdout_dropped_bytes"] > 0,
        "stderr": payload["stderr_dropped_bytes"] > 0,
    }
    return payload


@router.post("/api/terminal-pty/jobs/{job_id}/cancel")
async def cancel_attached_job(
    services: Annotated[AppServices, Depends(get_app_services)], job_id: str,
) -> dict[str, Any]:
    """One-click stop: ``JobEngine.cancel`` kills the tree before settling."""
    try:
        engine = _job_engine(services)
        cancelled = await engine.cancel(job_id)
        view = engine.get(job_id)
        job = _job_payload(view) if view else None
        return {"job_id": job_id, "cancelled": cancelled, "job": job}
    except Exception as exc:  # noqa: BLE001
        raise _job_error(exc) from exc
