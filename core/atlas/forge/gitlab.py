"""GitLab adapter: merge request metadata, assembled unified diff and batch review publication."""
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

_REVIEWER_STATES: dict[ReviewEvent, str | None] = {
    ReviewEvent.COMMENT: "reviewed",
    ReviewEvent.REQUEST_CHANGES: "requested_changes",
    ReviewEvent.APPROVE: None,
}


class GitLabProvider(BaseForgeProvider):
    """GitLab REST access (``/api/v4``), with injectable transport and base URL."""

    forge = "gitlab"
    hosts = ("gitlab.com",)
    label = "GitLab"
    change_request_noun = "merge-request"

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        base_url: str = "https://gitlab.com/api/v4",
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(transport=transport, base_url=base_url, token=token, timeout=timeout)

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["PRIVATE-TOKEN"] = self.token
        return headers

    def _merge_request_path(self, ref: ChangeRequestRef) -> str:
        self._ensure_host(ref)
        project = quote(ref.repository.project_path, safe="")
        return f"/projects/{project}/merge_requests/{int(ref.number)}"

    def fetch(self, ref: ChangeRequestRef) -> ChangeRequestSnapshot:
        response = self._request(
            "GET", self._merge_request_path(ref), operation="read merge request",
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab returned a non-object merge request payload",
                details={"url": response.url},
            )
        head_sha = str(payload.get("sha") or "").strip()
        if not head_sha:
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab merge request payload has no head commit",
                details={"url": response.url, "number": ref.number},
            )
        diff_refs = payload.get("diff_refs") if isinstance(payload.get("diff_refs"), dict) else {}
        author = payload.get("author") if isinstance(payload.get("author"), dict) else {}
        raw_state = str(payload.get("state") or "opened")
        state = {"opened": "open", "merged": "merged", "closed": "closed",
                 "locked": "closed"}.get(raw_state, raw_state)
        return ChangeRequestSnapshot(
            ref=ref,
            url=str(payload.get("web_url") or self.change_request_url(ref)),
            title=str(payload.get("title") or ""),
            state=state,
            draft=bool(payload.get("draft") or payload.get("work_in_progress")),
            author=str(author.get("username") or "").strip() or None,
            head_branch=str(payload.get("source_branch") or ""),
            head_sha=head_sha,
            base_branch=str(payload.get("target_branch") or ""),
            base_sha=str(diff_refs.get("base_sha") or "").strip() or None,
            additions=int(payload.get("additions") or 0),
            deletions=int(payload.get("deletions") or 0),
            mergeable=None,
            updated_at=str(payload.get("updated_at") or "").strip() or None,
        )

    def _newest_version(
        self,
        ref: ChangeRequestRef,
        *,
        head_sha: str | None = None,
        mismatch_code: ForgeErrorCode = ForgeErrorCode.STALE,
    ) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"{self._merge_request_path(ref)}/versions?per_page=1",
            operation="read merge request diff versions",
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab returned an invalid diff version listing",
                details={"url": response.url},
            )
        if not payload:
            raise ForgeError(
                mismatch_code,
                f"merge request {ref.number} has no diff version yet",
                details={"number": ref.number},
            )
        version = payload[0]
        if not isinstance(version, dict):
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab returned an invalid diff version entry",
                details={"url": response.url},
            )
        version_head = str(version.get("head_commit_sha") or "").strip()
        if not version_head:
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab diff version has no head commit",
                details={"url": response.url},
            )
        if head_sha and version_head.lower() != str(head_sha).lower():
            raise ForgeError(
                mismatch_code,
                f"merge request head moved from {head_sha} to {version_head}",
                details={"expected": str(head_sha), "actual": version_head},
            )
        return version

    def diff(self, ref: ChangeRequestRef, *, head_sha: str | None = None) -> str:
        version = self._newest_version(ref, head_sha=head_sha)
        real_size = str(version.get("real_size") or "")
        if real_size.endswith("+"):
            raise ForgeError(
                ForgeErrorCode.TOO_LARGE,
                f"merge request {ref.number} changes more files than GitLab lists",
                details={"real_size": real_size},
            )
        version_id = version.get("id")
        if version_id is None:
            raise ForgeError(ForgeErrorCode.UNAVAILABLE, "GitLab diff version has no id")
        response = self._request(
            "GET",
            f"{self._merge_request_path(ref)}/versions/"
            f"{quote(str(version_id), safe='')}?unidiff=true",
            operation="read merge request diff version",
        )
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("diffs"), list):
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "GitLab returned an invalid merge request diff payload",
                details={"url": response.url},
            )
        return _assemble_unified_diff(payload["diffs"])

    def publish_review(self, ref: ChangeRequestRef, request: PublishRequest) -> PublicationReceipt:
        request.validate()
        current = self.fetch(ref)
        if current.head_sha.lower() != request.head_sha.lower():
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                "merge request head moved before publication",
                details={
                    "expected_head_sha": request.head_sha,
                    "actual_head_sha": current.head_sha,
                },
            )
        version = self._newest_version(
            ref, head_sha=request.head_sha, mismatch_code=ForgeErrorCode.CONFLICT,
        )
        version_commits = (
            str(version.get("base_commit_sha") or current.base_sha or request.head_sha),
            str(version.get("start_commit_sha") or current.base_sha or request.head_sha),
            str(version.get("head_commit_sha") or request.head_sha),
        )
        remote_ids: list[str] = []
        try:
            for comment in request.comments:
                payload = {
                    "note": comment.body,
                    "position": _position_payload(version_commits, comment),
                }
                response = self._request(
                    "POST",
                    f"{self._merge_request_path(ref)}/draft_notes",
                    operation="create merge request draft note",
                    body=payload,
                    ok_statuses=(200, 201),
                )
                draft = response.json()
                draft_id = draft.get("id") if isinstance(draft, dict) else None
                if draft_id is None:
                    raise ForgeError(
                        ForgeErrorCode.UNKNOWN,
                        "GitLab accepted a draft note with an unreadable response",
                        details={"url": response.url, "created": list(remote_ids)},
                    )
                remote_ids.append(str(draft_id))
            event = ReviewEvent.parse(request.event)
            if event is ReviewEvent.APPROVE:
                self._request(
                    "POST",
                    f"{self._merge_request_path(ref)}/approve",
                    operation="approve merge request",
                    body={"sha": request.head_sha},
                    ok_statuses=(200, 201, 204),
                )
            if request.comments:
                publish_body: dict[str, Any] = {}
                if str(request.summary or "").strip():
                    publish_body["note"] = str(request.summary)
                reviewer_state = _REVIEWER_STATES[event]
                if reviewer_state is not None:
                    publish_body["reviewer_state"] = reviewer_state
                self._request(
                    "POST",
                    f"{self._merge_request_path(ref)}/draft_notes/bulk_publish",
                    operation="publish merge request review",
                    body=publish_body,
                    ok_statuses=(200, 201, 204),
                )
            elif str(request.summary or "").strip():
                self._request(
                    "POST",
                    f"{self._merge_request_path(ref)}/notes",
                    operation="publish merge request note",
                    body={"body": str(request.summary)},
                    ok_statuses=(200, 201),
                )
        except ForgeError:
            # Draft notes are visible only to their author; remove the ones this attempt made.
            for draft_id in remote_ids:
                try:
                    self.revoke_draft(ref, draft_id)
                except ForgeError:
                    pass
            raise
        return PublicationReceipt(
            provider=self.forge,
            comment_count=len(request.comments),
            remote_ids=tuple(remote_ids),
            url=self.change_request_url(ref),
        )

    def revoke_draft(self, ref: ChangeRequestRef, draft_id: str) -> None:
        draft = str(draft_id or "").strip()
        if not draft:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "GitLab draft note id is required")
        self._request(
            "DELETE",
            f"{self._merge_request_path(ref)}/draft_notes/{quote(draft, safe='')}",
            operation="withdraw merge request draft note",
            ok_statuses=(200, 204),
        )

    def change_request_url(self, ref: ChangeRequestRef) -> str:
        repository = ref.repository
        return (
            f"https://{repository.host}/{repository.owner}/{repository.name}"
            f"/-/merge_requests/{int(ref.number)}"
        )


def _assemble_unified_diff(files: list[Any]) -> str:
    """Join GitLab's per-file diffs into one Git-style unified patch."""
    parts: list[str] = []
    ordered = [item for item in files if isinstance(item, dict)]
    ordered.sort(
        key=lambda item: (str(item.get("old_path") or ""), str(item.get("new_path") or "")),
    )
    for file in ordered:
        old_path = str(file.get("old_path") or "")
        new_path = str(file.get("new_path") or "")
        if not old_path and not new_path:
            continue
        header = [f"diff --git a/{old_path} b/{new_path}"]
        if bool(file.get("new_file")):
            header.append(f"new file mode {file.get('b_mode') or '100644'}")
        elif bool(file.get("deleted_file")):
            header.append(f"deleted file mode {file.get('a_mode') or '100644'}")
        elif file.get("a_mode") is not None and file.get("b_mode") is not None \
                and file.get("a_mode") != file.get("b_mode"):
            header.extend([f"old mode {file.get('a_mode')}", f"new mode {file.get('b_mode')}"])
        if bool(file.get("renamed_file")):
            header.extend([f"rename from {old_path}", f"rename to {new_path}"])
        body = str(file.get("diff") or "")
        if body and not body.endswith("\n"):
            body += "\n"
        separator = "\n"
        parts.append(f"{separator.join(header)}\n{body}")
    return "".join(parts)


def _position_payload(commits: tuple[str, str, str], comment: ForgeLineComment) -> dict[str, Any]:
    base, start, head = commits
    path = comment.path
    side = comment.side
    payload: dict[str, Any] = {
        "position_type": "text",
        "base_sha": base,
        "start_sha": start,
        "head_sha": head,
        "old_path": path,
        "new_path": path,
        "old_line": None if side == "R" else int(comment.end_line),
        "new_line": int(comment.end_line) if side == "R" else None,
    }
    if int(comment.start_line or 0) != comment.end_line:
        payload["line_range"] = {
            "start": _range_line(int(comment.start_line or 0), side),
            "end": _range_line(int(comment.end_line), side),
        }
    return payload


def _range_line(line: int, side: str) -> dict[str, Any]:
    if side == "R":
        return {"type": "new", "old_line": None, "new_line": line}
    return {"type": "old", "old_line": line, "new_line": None}
