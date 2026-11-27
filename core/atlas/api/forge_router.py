"""``/api/forge`` router: provider reads, review queues and explicit AutoReview.

This namespace is intentionally separate from the existing ``/api/review`` surface
(``atlas.review.engine.register_review_routes``); no method+path is redefined. The
router never constructs a provider on its own: it resolves the app's
``state.forge_service`` (or the lazily configured default) and all network access uses
that provider's injected base URL/transport.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from atlas.design import audit_project, import_design_tokens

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
@router.get("/design/templates")
def list_design_templates() -> dict[str, Any]:
    """Return the built-in design starter index, grouped by use case."""
    return {"templates": [dict(item) for item in DESIGN_TEMPLATES], "count": len(DESIGN_TEMPLATES)}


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
