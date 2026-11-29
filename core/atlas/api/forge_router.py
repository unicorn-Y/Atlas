"""``/api/forge`` router: provider reads, review queues and explicit AutoReview.

This namespace is intentionally separate from the existing ``/api/review`` surface
(``atlas.review.engine.register_review_routes``); no method+path is redefined. The
router never constructs a provider on its own: it resolves the app's
``state.forge_service`` (or the lazily configured default) and all network access uses
that provider's injected base URL/transport.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from atlas.design import (
    SourceEditError,
    apply_source_edits,
    audit_project,
    clear_session,
    import_design_tokens,
    ingest_signals,
    inspect_element,
    plan_source_edits,
    rollback_source_edits,
    runtime_descriptor,
    session_snapshot,
)
from atlas.forge.errors import ForgeError
from atlas.forge.models import (
    ChangeRequestRef,
    ForgeLineComment,
    ForgeRepository,
    ReviewEvent,
)
from atlas.forge.service import ForgeService, default_forge_service

router = APIRouter(prefix="/api/forge", tags=["forge"])


class RepositoryBody(BaseModel):
    model_config = {"extra": "forbid"}

    forge: str = Field(min_length=1, max_length=32)
    host: str = Field(default="", max_length=253)
    owner: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)


class ChangeRequestBody(BaseModel):
    model_config = {"extra": "forbid"}

    repository: RepositoryBody
    number: int = Field(ge=1)


class LineCommentBody(BaseModel):
    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=4096)
    body: str = Field(default="", max_length=65535)
    line: int = Field(ge=1)
    side: Literal["L", "R"] = "R"
    start_line: int | None = Field(default=None, ge=1)

    def to_comment(self) -> ForgeLineComment:
        return ForgeLineComment(
            path=self.path,
            body=self.body,
            side=self.side,
            line=self.line,
            start_line=self.start_line,
        )


class CreateQueueBody(BaseModel):
    model_config = {"extra": "forbid"}

    ref: ChangeRequestBody
    head_sha: str = Field(default="", max_length=128)
    comments: list[LineCommentBody] = Field(default_factory=list)
    summary: str = Field(default="", max_length=20000)
    event: Literal["comment", "approve", "request-changes"] = "comment"


class AddCommentsBody(BaseModel):
    model_config = {"extra": "forbid"}

    comments: list[LineCommentBody] = Field(min_length=1)
    summary: str | None = Field(default=None, max_length=20000)
    event: Literal["comment", "approve", "request-changes"] | None = None


class PublishBody(BaseModel):
    model_config = {"extra": "forbid"}

    confirm: bool = False
    head_sha: str = Field(default="", max_length=128)


class AutoReviewBody(BaseModel):
    model_config = {"extra": "forbid"}

    ref: ChangeRequestBody
    head_sha: str | None = Field(default=None, max_length=128)
    mode: Literal["dry-run", "queue", "publish"] = "queue"
    confirm: bool = False
    summary: str | None = Field(default=None, max_length=20000)


class DesignImportBody(BaseModel):
    model_config = {"extra": "forbid"}

    project_path: str = Field(min_length=1, max_length=4096)
    paths: list[str] | None = Field(default=None, max_length=300)


class DesignAuditBody(BaseModel):
    model_config = {"extra": "forbid"}

    project_path: str = Field(min_length=1, max_length=4096)


class InspectBoxModel(BaseModel):
    model_config = {"extra": "ignore"}

    x: float = 0
    y: float = 0
    width: float = Field(default=0, ge=0)
    height: float = Field(default=0, ge=0)


class InspectPathSegment(BaseModel):
    model_config = {"extra": "ignore", "populate_by_name": True}

    tag: str = Field(min_length=1, max_length=64)
    id: str = Field(default="", max_length=256)
    classes: list[str] = Field(default_factory=list, max_length=32)
    test_id: str = Field(default="", max_length=256, alias="testId")
    index: int | None = Field(default=None, ge=1, le=10000)
    sibling_count: int | None = Field(default=None, ge=1, le=10000, alias="siblingCount")


class InspectElementBody(BaseModel):
    model_config = {"extra": "ignore", "populate_by_name": True}

    tag: str = Field(min_length=1, max_length=64)
    id: str = Field(default="", max_length=256)
    classes: list[str] = Field(default_factory=list, max_length=32)
    attributes: dict[str, str] = Field(default_factory=dict)
    text: str = Field(default="", max_length=4000)
    computed_styles: dict[str, str] = Field(default_factory=dict, alias="computedStyles")
    bounding_box: InspectBoxModel | None = Field(default=None, alias="boundingBox")
    path: list[InspectPathSegment] = Field(default_factory=list, max_length=48)
    class_match_count: int | None = Field(default=None, ge=0, alias="classMatchCount")
    html: str = Field(default="", max_length=4000)
    page_url: str = Field(default="", max_length=4096, alias="pageUrl")
    page_title: str = Field(default="", max_length=512, alias="pageTitle")

    @field_validator("attributes", "computed_styles", mode="after")
    @classmethod
    def _bounded_map(cls, value: dict[str, str]) -> dict[str, str]:
        return {str(key)[:80]: str(item)[:400] for key, item in list(value.items())[:256]}


class DesignInspectBody(BaseModel):
    model_config = {"extra": "forbid"}

    project_path: str = Field(min_length=1, max_length=4096)
    element: InspectElementBody
    max_source_files: int | None = Field(default=None, ge=1, le=400)


class DesignEditBody(BaseModel):
    """One inspector suggestion applied to one project-relative stylesheet."""

    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=4096)
    line: int | None = Field(default=None, ge=1, le=1_000_000)
    property: str = Field(min_length=1, max_length=64)
    token: str = Field(min_length=2, max_length=82)
    current: str = Field(default="", max_length=200)


class DesignApplyBody(BaseModel):
    model_config = {"extra": "forbid"}

    project_path: str = Field(min_length=1, max_length=4096)
    dry_run: bool = True
    confirm: str = Field(default="", max_length=256)
    expected_sha256: dict[str, str] = Field(default_factory=dict)
    edits: list[DesignEditBody] = Field(min_length=1, max_length=50)


class DesignRollbackBody(BaseModel):
    model_config = {"extra": "forbid"}

    project_path: str = Field(min_length=1, max_length=4096)
    transaction_id: str = Field(min_length=1, max_length=64)
    confirm: bool = False
    force: bool = False


class DesignSignalEventBody(BaseModel):
    model_config = {"extra": "ignore", "populate_by_name": True}

    type: str = Field(default="", max_length=40)
    event_type: str = Field(default="", max_length=40)
    ts: int | None = None
    target: str = Field(default="", max_length=2000)
    selector: str = Field(default="", max_length=2000)
    tag: str = Field(default="", max_length=64)
    text: str = Field(default="", max_length=2000)
    attribute: str = Field(default="", max_length=200)
    attributes: list[str] = Field(default_factory=list, max_length=32)
    added: int | None = None
    removed: int | None = None
    value: float | str | None = None
    value_length: int | None = Field(default=None, alias="valueLength")
    input_type: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=200)
    field: str = Field(default="", max_length=200)
    duration: float | None = None
    metric: str = Field(default="", max_length=40)
    sources: list[str] = Field(default_factory=list, max_length=16)
    had_recent_input: bool = Field(default=False, alias="hadRecentInput")
    attribution: str = Field(default="", max_length=200)


class DesignSignalsBody(BaseModel):
    model_config = {"extra": "forbid", "populate_by_name": True}

    session_id: str = Field(min_length=1, max_length=64)
    events: list[DesignSignalEventBody] = Field(default_factory=list, max_length=200)


DESIGN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {"id": "product-dashboard", "name": "Product dashboard", "category": "product", "description": "A clear data dashboard with compact navigation, accessible contrast and responsive cards.", "deliverables": ["web-app", "prototype"]},
    {"id": "marketing-landing", "name": "Marketing landing page", "category": "marketing", "description": "A focused landing page with a strong hero, proof points, feature sections and a direct call to action.", "deliverables": ["website", "campaign"]},
    {"id": "editorial-portfolio", "name": "Editorial portfolio", "category": "portfolio", "description": "A typography-led portfolio for work samples, case studies and contact details.", "deliverables": ["portfolio", "website"]},
    {"id": "mobile-commerce", "name": "Mobile commerce", "category": "commerce", "description": "A mobile-first storefront with product discovery, product detail and clear purchase actions.", "deliverables": ["web-app", "prototype"]},
)


@contextmanager
def _forge_errors() -> Iterator[None]:
    try:
        yield
    except ForgeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_dict()) from exc


def _service(request: Request) -> ForgeService:
    service = getattr(request.app.state, "forge_service", None)
    return service if service is not None else default_forge_service()


def _ref(service: ForgeService, body: ChangeRequestBody) -> ChangeRequestRef:
    provider = service.registry.require(body.repository.forge)
    host = str(body.repository.host or "").strip() or provider.hosts[0]
    ref = ChangeRequestRef(
        repository=ForgeRepository(
            forge=provider.forge,
            host=host,
            owner=body.repository.owner,
            name=body.repository.name,
        ),
        number=int(body.number),
    )
    service.ensure_host(provider, ref)
    return ref


def _ref_from_path(service: ForgeService, forge: str, owner: str, name: str, number: int,
                   host: str) -> ChangeRequestRef:
    provider = service.registry.require(forge)
    resolved_host = str(host or "").strip() or provider.hosts[0]
    ref = ChangeRequestRef(
        repository=ForgeRepository(
            forge=provider.forge, host=resolved_host, owner=owner, name=name,
        ),
        number=int(number),
    )
    service.ensure_host(provider, ref)
    return ref


# ----------------------------------------------------------- design resources
def _split_root_list(raw: str) -> list[str]:
    value = raw
    for separator in ("\r\n", "\n", "\r", os.pathsep):
        value = value.replace(separator, "\n")
    return [item.strip() for item in value.split("\n") if item.strip()]


def _flatten_roots(value: Any) -> Iterator[str]:
    if isinstance(value, (str, Path)):
        yield str(value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            if isinstance(item, (str, Path)):
                yield str(item)


def _configured_design_roots() -> list[str]:
    """Operator/0-config roots: explicit env allow-list, workspace root and drafts."""
    values: list[str] = []
    for name in ("ATLAS_DESIGN_ALLOWED_ROOTS", "ATLAS_WORKSPACE_ROOT"):
        raw = os.environ.get(name, "")
        if raw:
            values.extend(_split_root_list(raw))
    try:
        from atlas.config import DATA_ROOT

        draft_root = DATA_ROOT / "draft-workspaces"
        if draft_root.is_dir():
            values.append(str(draft_root))
    except (ImportError, OSError, RuntimeError):
        pass
    return values


def _existing_directory(value: str) -> Path | None:
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            return None
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved.is_dir() else None


async def _authorized_design_roots(request: Request) -> list[Path]:
    """Workspaces the inspector may read: app state overrides, registered projects."""
    values: list[str] = []
    state = request.app.state
    for attribute in ("design_allowed_roots", "workspace_roots", "allowed_paths", "workspace_path"):
        values.extend(_flatten_roots(getattr(state, attribute, None)))
    values.extend(_configured_design_roots())
    # The regular run flow records every workspace the user trusted for agent
    # writes in ``trusted-workspaces.json``. Those are exactly the folders the
    # design inspector must be allowed to edit; without this the panel 403s for
    # any folder that is not also a registered project.
    try:
        from atlas.config import get_config

        trust_path = get_config().db_path.parent / "trusted-workspaces.json"
        trusted = json.loads(trust_path.read_text(encoding="utf-8"))
        if isinstance(trusted, dict):
            values.extend(str(path) for path, allowed in trusted.items() if allowed is True)
    except (OSError, ValueError, TypeError, ImportError, RuntimeError):
        pass
    services = getattr(state, "services", None)
    projects = getattr(services, "projects", None) if services is not None else None
    if projects is not None:
        try:
            records = await projects.list_projects()
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, sqlite3.Error):
            records = []
        for record in records:
            if isinstance(record, dict):
                values.extend(_flatten_roots(record.get("workspace_path")))
                values.extend(_flatten_roots(record.get("workspace_paths")))
            else:
                values.extend(_flatten_roots(getattr(record, "workspace_path", "")))
                values.extend(_flatten_roots(getattr(record, "workspace_paths", [])))
    roots: list[Path] = []
    for value in values:
        resolved = _existing_directory(value)
        if resolved is not None and resolved not in roots:
            roots.append(resolved)
    return roots


def _authorize_design_project(project_path: str, roots: list[Path]) -> Path:
    try:
        resolved = Path(project_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"project_path is not an existing directory: {exc}",
        ) from exc
    if not resolved.is_dir():
        raise HTTPException(status_code=422, detail="project_path must point to a directory")
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise HTTPException(
            status_code=403,
            detail="project_path is outside the authorized workspaces",
        )
    return resolved


@router.get("/design/templates")
def list_design_templates() -> dict[str, Any]:
    """Return the built-in design starter index, grouped by use case."""
    return {"templates": [dict(item) for item in DESIGN_TEMPLATES], "count": len(DESIGN_TEMPLATES)}


@router.get("/design/runtime")
def get_design_page_runtime() -> dict[str, Any]:
    """Return the in-page token overlay/tweak runtime and its message contract."""
    return runtime_descriptor()


@router.post("/design/import")
def import_project_design_tokens(body: DesignImportBody) -> dict[str, Any]:
    """Read token-like values from a project without evaluating its config."""
    try:
        return import_design_tokens(body.project_path, body.paths)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/design/audit")
def run_static_design_audit(body: DesignAuditBody) -> dict[str, Any]:
    """Run bounded static checks for accessibility and design consistency."""
    try:
        return audit_project(body.project_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/design/inspect")
async def inspect_project_element(request: Request, body: DesignInspectBody) -> dict[str, Any]:
    """Map a browser element to a selector, project tokens and source hints.

    Read-only: the endpoint never writes project files and only accepts project
    roots that were authorized through app state, environment or registered
    projects.
    """
    project = _authorize_design_project(
        body.project_path, await _authorized_design_roots(request),
    )
    try:
        return await asyncio.to_thread(
            inspect_element,
            project,
            body.element.model_dump(),
            max_source_files=body.max_source_files,
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _source_edit_http_error(exc: SourceEditError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post("/design/apply")
async def apply_design_edits(request: Request, body: DesignApplyBody) -> dict[str, Any]:
    """Dry-run or apply inspector suggestions as minimal CSS variable edits.

    ``dry_run`` defaults to true and returns the original text, its sha256, a
    unified patch and a confirmation token. Applying requires that token, and
    the token is only valid while every file still matches the previewed hash.
    Replacements are constructed server-side (``<property>: var(--token)``);
    the body cannot carry arbitrary replacement text or scripts.
    """
    project = _authorize_design_project(
        body.project_path, await _authorized_design_roots(request),
    )
    edits = [edit.model_dump() for edit in body.edits]
    try:
        if body.dry_run:
            return await asyncio.to_thread(plan_source_edits, project, edits)
        return await asyncio.to_thread(
            apply_source_edits,
            project,
            edits,
            confirm=body.confirm,
            expected_sha256=body.expected_sha256,
        )
    except SourceEditError as exc:
        raise _source_edit_http_error(exc) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/design/rollback")
async def rollback_design_edits(request: Request, body: DesignRollbackBody) -> dict[str, Any]:
    """Restore the originals of one applied design transaction."""
    if not body.confirm:
        raise HTTPException(
            status_code=409, detail="rollback requires confirm=true",
        )
    project = _authorize_design_project(
        body.project_path, await _authorized_design_roots(request),
    )
    try:
        return await asyncio.to_thread(
            rollback_source_edits,
            project,
            body.transaction_id,
            force=body.force,
        )
    except SourceEditError as exc:
        raise _source_edit_http_error(exc) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/design/signals")
def ingest_page_signals(body: DesignSignalsBody) -> dict[str, Any]:
    """Ingest one drained page-signal batch; values are redacted server-side."""
    events = [event.model_dump() for event in body.events]
    try:
        return ingest_signals(body.session_id, events)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/design/signals/{session_id}")
def read_page_signals(session_id: str) -> dict[str, Any]:
    """Return the bounded timeline and performance summary for one session."""
    return session_snapshot(session_id)


@router.delete("/design/signals/{session_id}")
def clear_page_signals(session_id: str) -> dict[str, Any]:
    """Stop storing signals for a session (explicit panel cleanup)."""
    return clear_session(session_id)


# --------------------------------------------------------------------- providers
@router.get("/providers")
def list_providers(request: Request) -> dict[str, Any]:
    with _forge_errors():
        service = _service(request)
        providers = [provider.describe() for provider in service.providers()]
        return {"providers": providers, "count": len(providers)}


# ---------------------------------------------------------------- change requests
@router.get("/change-requests/{forge}/{owner}/{name}/{number}")
def read_change_request(
    request: Request,
    forge: str,
    owner: str,
    name: str,
    number: int,
    host: Annotated[str, Query(max_length=253)] = "",
) -> dict[str, Any]:
    with _forge_errors():
        service = _service(request)
        ref = _ref_from_path(service, forge, owner, name, number, host)
        snapshot = service.provider_for(ref).fetch(ref)
        return snapshot.to_dict()


@router.get("/change-requests/{forge}/{owner}/{name}/{number}/diff")
def read_change_request_diff(
    request: Request,
    forge: str,
    owner: str,
    name: str,
    number: int,
    host: Annotated[str, Query(max_length=253)] = "",
    head_sha: Annotated[str, Query(max_length=128)] = "",
) -> dict[str, Any]:
    with _forge_errors():
        service = _service(request)
        ref = _ref_from_path(service, forge, owner, name, number, host)
        provider = service.provider_for(ref)
        snapshot = provider.fetch(ref)
        requested = str(head_sha or "").strip() or snapshot.head_sha
        diff = provider.diff(ref, head_sha=requested)
        return {
            "ref": ref.to_dict(),
            "head_sha": snapshot.head_sha,
            "diff": diff,
            "bytes": len(diff.encode("utf-8")),
        }


# ------------------------------------------------------------------ review queues
@router.post("/reviews")
def create_review_queue(request: Request, body: CreateQueueBody) -> dict[str, Any]:
    with _forge_errors():
        service = _service(request)
        ref = _ref(service, body.ref)
        comments = [item.to_comment() for item in body.comments]
        queue = service.create_queue(
            ref,
            head_sha=body.head_sha,
            comments=comments,
            summary=body.summary,
            event=ReviewEvent.parse(body.event),
        )
        return queue.snapshot()


@router.get("/reviews/{queue_id}")
def read_review_queue(request: Request, queue_id: str) -> dict[str, Any]:
    with _forge_errors():
        return _service(request).get_queue(queue_id).snapshot()


@router.post("/reviews/{queue_id}/comments")
def add_review_comments(request: Request, queue_id: str, body: AddCommentsBody) -> dict[str, Any]:
    with _forge_errors():
        queue = _service(request).get_queue(queue_id)
        comments = [item.to_comment() for item in body.comments]
        return queue.add_comments(
            comments,
            summary=body.summary,
            event=ReviewEvent.parse(body.event) if body.event is not None else None,
        )


@router.delete("/reviews/{queue_id}/comments/{item_id}")
def cancel_review_comment(request: Request, queue_id: str, item_id: str) -> dict[str, Any]:
    with _forge_errors():
        return _service(request).get_queue(queue_id).cancel(item_id)


@router.post("/reviews/{queue_id}/publish")
def publish_review_queue(request: Request, queue_id: str, body: PublishBody) -> dict[str, Any]:
    with _forge_errors():
        queue = _service(request).get_queue(queue_id)
        receipt = queue.publish(
            confirm=body.confirm,
            head_sha=str(body.head_sha or "").strip() or None,
        )
        return {"queue": queue.snapshot(), "receipt": receipt.to_dict()}


@router.delete("/reviews/{queue_id}")
def discard_review_queue(request: Request, queue_id: str) -> dict[str, Any]:
    with _forge_errors():
        return _service(request).discard_queue(queue_id)


# -------------------------------------------------------------------- auto review
@router.post("/auto-review")
def run_auto_review(request: Request, body: AutoReviewBody) -> dict[str, Any]:
    with _forge_errors():
        service = _service(request)
        ref = _ref(service, body.ref)
        result = service.auto_review(
            ref,
            head_sha=body.head_sha,
            mode=body.mode,
            confirm=body.confirm,
            summary=body.summary,
        )
        return result.to_dict()
