"""GitHub adapter: pull request metadata, unified diff and batch review publication."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from atlas.forge.errors import ForgeError, ForgeErrorCode
from atlas.forge.models import (
    ChangeRequestRef,
    ChangeRequestSnapshot,
    ForgeLineComment,
    PublicationReceipt,
    PublishRequest,
    ReviewEvent,
)
from atlas.forge.provider import BaseForgeProvider
from atlas.forge.transport import HttpTransport

_REVIEW_EVENTS: dict[ReviewEvent, str] = {
    ReviewEvent.COMMENT: "COMMENT",
    ReviewEvent.APPROVE: "APPROVE",
    ReviewEvent.REQUEST_CHANGES: "REQUEST_CHANGES",
}


class GitHubProvider(BaseForgeProvider):
    """GitHub REST access; the transport and base URL are always injectable."""

    forge = "github"
    hosts = ("github.com",)
    label = "GitHub"
    change_request_noun = "pull-request"

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        base_url: str = "https://api.github.com",
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(transport=transport, base_url=base_url, token=token, timeout=timeout)

    def _auth_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _pull_path(self, ref: ChangeRequestRef) -> str:
        self._ensure_host(ref)
        repository = ref.repository
        owner = quote(repository.owner, safe="")
        name = quote(repository.name, safe="")
        return f"/repos/{owner}/{name}/pulls/{int(ref.number)}"

    def fetch(self, ref: ChangeRequestRef) -> ChangeRequestSnapshot:
        response = self._request(
            "GET", self._pull_path(ref), operation="read pull request",
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitHub returned a non-object pull request payload",
                details={"url": response.url},
            )
        head = payload.get("head") if isinstance(payload.get("head"), dict) else {}
        base = payload.get("base") if isinstance(payload.get("base"), dict) else {}
        head_sha = str(head.get("sha") or "").strip()
        if not head_sha:
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitHub pull request payload has no head commit",
                details={"url": response.url, "number": ref.number},
            )
        merged = bool(payload.get("merged_at"))
        state = "merged" if merged else (
            "closed" if str(payload.get("state")) == "closed" else "open"
        )
        mergeable_raw = payload.get("mergeable")
        mergeable = mergeable_raw if isinstance(mergeable_raw, bool) else None
        user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        return ChangeRequestSnapshot(
            ref=ref,
            url=str(payload.get("html_url") or self.change_request_url(ref)),
            title=str(payload.get("title") or ""),
            state=state,
            draft=bool(payload.get("draft", False)),
            author=str(user.get("login") or "").strip() or None,
            head_branch=str(head.get("ref") or ""),
            head_sha=head_sha,
            base_branch=str(base.get("ref") or ""),
            base_sha=str(base.get("sha") or "").strip() or None,
            additions=int(payload.get("additions") or 0),
            deletions=int(payload.get("deletions") or 0),
            mergeable=mergeable,
            updated_at=str(payload.get("updated_at") or "").strip() or None,
        )

    def diff(self, ref: ChangeRequestRef, *, head_sha: str | None = None) -> str:
        response = self._request(
            "GET",
            self._pull_path(ref),
            operation="read pull request diff",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        reported_head = str(
            response.headers.get("x-forge-head-sha")
            or response.headers.get("x-github-head-sha")
            or ""
        ).strip()
        if head_sha:
            if reported_head and reported_head.lower() != str(head_sha).lower():
                raise ForgeError(
                    ForgeErrorCode.STALE,
                    f"pull request head moved from {head_sha} to {reported_head}",
                    details={"expected": str(head_sha), "actual": reported_head},
                )
            if not reported_head:
                # The response did not name its commit; confirm it with the metadata read.
                current = self.fetch(ref)
                if current.head_sha.lower() != str(head_sha).lower():
                    raise ForgeError(
                        ForgeErrorCode.STALE,
                        f"pull request head moved from {head_sha} to {current.head_sha}",
                        details={"expected": str(head_sha), "actual": current.head_sha},
                    )
        return response.text()

    def publish_review(self, ref: ChangeRequestRef, request: PublishRequest) -> PublicationReceipt:
        request.validate()
        current = self.fetch(ref)
        if current.head_sha.lower() != request.head_sha.lower():
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                "pull request head moved before publication",
                details={
                    "expected_head_sha": request.head_sha,
                    "actual_head_sha": current.head_sha,
                },
            )
        payload = {
            "commit_id": request.head_sha,
            "event": _REVIEW_EVENTS[ReviewEvent.parse(request.event)],
            "body": str(request.summary or ""),
        }
        if request.comments:
            payload["comments"] = [_comment_payload(comment) for comment in request.comments]
        response = self._request(
            "POST",
            f"{self._pull_path(ref)}/reviews",
            operation="publish pull request review",
            body=payload,
            ok_statuses=(200, 201),
        )
        try:
            body = response.json()
        except ForgeError as exc:
            raise ForgeError(
                ForgeErrorCode.UNKNOWN,
                "GitHub accepted the review with an unreadable response; "
                "verify the review before retrying",
                details={"url": response.url, "status": response.status},
            ) from exc
        review_id = body.get("id") if isinstance(body, dict) else None
        url = str(body.get("html_url") or "").strip() if isinstance(body, dict) else ""
        if not url:
            suffix = f"#pullrequestreview-{review_id}" if review_id is not None else ""
            url = f"{self.change_request_url(ref)}{suffix}"
        return PublicationReceipt(
            provider=self.forge,
            comment_count=len(request.comments),
            remote_ids=(str(review_id),) if review_id is not None else (),
            url=url,
        )

    def revoke_draft(self, ref: ChangeRequestRef, draft_id: str) -> None:
        draft = str(draft_id or "").strip()
        if not draft:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "GitHub draft review id is required")
        self._request(
            "DELETE",
            f"{self._pull_path(ref)}/reviews/{quote(draft, safe='')}",
            operation="withdraw pull request review",
            ok_statuses=(200, 204),
        )

    def change_request_url(self, ref: ChangeRequestRef) -> str:
        repository = ref.repository
        return (
            f"https://{repository.host}/{repository.owner}/{repository.name}"
            f"/pull/{int(ref.number)}"
        )


def _comment_payload(comment: ForgeLineComment) -> dict[str, Any]:
    comment.validate()
    side = "RIGHT" if comment.side == "R" else "LEFT"
    payload: dict[str, Any] = {
        "path": comment.path,
        "body": comment.body,
        "line": comment.end_line,
        "side": side,
    }
    if int(comment.start_line or 0) != comment.end_line:
        payload["start_line"] = int(comment.start_line or 0)
        payload["start_side"] = side
    return payload
