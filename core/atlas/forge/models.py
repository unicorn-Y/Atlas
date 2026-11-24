"""Provider-neutral forge vocabulary: repositories, change requests, line comments.

These dataclasses are the only values GitHub and GitLab adapters, the review queue and
AutoReview exchange. They deliberately avoid provider-specific fields so a queue or a
test never has to know which host will receive the write.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from atlas.forge.errors import ForgeError, ForgeErrorCode


@dataclass(frozen=True)
class ForgeRepository:
    """One repository on a code host, addressed the way its provider spells it."""

    forge: str
    host: str
    owner: str
    name: str

    def __post_init__(self) -> None:
        if not str(self.forge or "").strip():
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "repository forge is required")
        if not str(self.host or "").strip():
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "repository host is required")
        if not str(self.owner or "").strip():
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "repository owner is required")
        if not str(self.name or "").strip():
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "repository name is required")

    @property
    def project_path(self) -> str:
        return f"{self.owner}/{self.name}"

    def to_dict(self) -> dict[str, str]:
        return {"forge": self.forge, "host": self.host, "owner": self.owner, "name": self.name}


@dataclass(frozen=True)
class ChangeRequestRef:
    """One pull request (GitHub) or merge request (GitLab)."""

    repository: ForgeRepository
    number: int

    def __post_init__(self) -> None:
        try:
            number = int(self.number)
        except (TypeError, ValueError) as exc:
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT, "change request number must be an integer",
            ) from exc
        if number <= 0:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "change request number must be positive")
        object.__setattr__(self, "number", number)

    @property
    def key(self) -> str:
        repository = self.repository
        return (
            f"{repository.forge}:{repository.host}/"
            f"{repository.owner}/{repository.name}#{self.number}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {"repository": self.repository.to_dict(), "number": self.number, "key": self.key}


@dataclass(frozen=True)
class ChangeRequestSnapshot:
    """Metadata read from a code host at one moment."""

    ref: ChangeRequestRef
    url: str
    title: str
    state: str
    draft: bool
    author: str | None
    head_branch: str
    head_sha: str
    base_branch: str
    base_sha: str | None = None
    additions: int = 0
    deletions: int = 0
    mergeable: bool | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref.to_dict(),
            "url": self.url,
            "title": self.title,
            "state": self.state,
            "draft": self.draft,
            "author": self.author,
            "head_branch": self.head_branch,
            "head_sha": self.head_sha,
            "base_branch": self.base_branch,
            "base_sha": self.base_sha,
            "additions": self.additions,
            "deletions": self.deletions,
            "mergeable": self.mergeable,
            "updated_at": self.updated_at,
        }


class ReviewEvent(StrEnum):
    """Decision a published batch review records."""

    COMMENT = "comment"
    APPROVE = "approve"
    REQUEST_CHANGES = "request-changes"

    @classmethod
    def parse(cls, value: ReviewEvent | str | None) -> ReviewEvent:
        if isinstance(value, cls):
            return value
        normalized = str(value or cls.COMMENT.value).strip().lower().replace("_", "-")
        aliases = {"requestchanges": cls.REQUEST_CHANGES, "request-changes": cls.REQUEST_CHANGES}
        if normalized in aliases:
            return aliases[normalized]
        try:
            return cls(normalized)
        except ValueError as exc:
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                f"unsupported review event: {value}",
                details={"allowed": [item.value for item in cls]},
            ) from exc


@dataclass(frozen=True)
class ForgeLineComment:
    """One inline comment addressed to the old (``L``) or new (``R``) side of a diff."""

    path: str
    body: str
    line: int
    side: str = "R"
    start_line: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", str(self.path or "").strip())
        object.__setattr__(self, "body", str(self.body or ""))
        side = str(self.side or "R").upper()
        object.__setattr__(self, "side", side)
        try:
            end = int(self.line)
            start = int(self.start_line if self.start_line is not None else end)
        except (TypeError, ValueError) as exc:
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                "comment line numbers must be integers",
                details={"path": self.path},
            ) from exc
        object.__setattr__(self, "line", end)
        object.__setattr__(self, "start_line", start)

    @property
    def end_line(self) -> int:
        return int(self.line)

    def validate(self) -> None:
        if not self.path:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "comment path is required")
        if not self.body.strip():
            raise ForgeError(
                ForgeErrorCode.EMPTY_CONTENT,
                f"comment on {self.path} has an empty body",
                details={"path": self.path},
            )
        if self.side not in ("L", "R"):
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                f"comment side must be L or R, not {self.side!r}",
                details={"path": self.path},
            )
        if int(self.start_line) < 1 or int(self.line) < 1:
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                "comment line numbers are 1-based",
                details={"path": self.path, "start_line": self.start_line, "line": self.line},
            )
        if int(self.start_line) > int(self.line):
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                "comment start_line must not exceed line",
                details={"path": self.path, "start_line": self.start_line, "line": self.line},
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "body": self.body,
            "side": self.side,
            "start_line": int(self.start_line),
            "end_line": self.end_line,
        }


@dataclass(frozen=True)
class PublishRequest:
    """The comments and decision of one explicit batch publication."""

    head_sha: str
    comments: tuple[ForgeLineComment, ...] = field(default_factory=tuple)
    summary: str = ""
    event: ReviewEvent = ReviewEvent.COMMENT
    base_sha: str | None = None

    def validate(self) -> None:
        if not str(self.head_sha or "").strip():
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "publication requires head_sha")
        if not self.comments and not str(self.summary or "").strip():
            raise ForgeError(
                ForgeErrorCode.EMPTY_CONTENT,
                "publication requires at least one line comment or a summary",
            )
        for comment in self.comments:
            comment.validate()


@dataclass(frozen=True)
class PublicationReceipt:
    """What a host confirmed after one batch publication."""

    provider: str
    comment_count: int
    remote_ids: tuple[str, ...] = field(default_factory=tuple)
    url: str = ""
    published_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "comment_count": self.comment_count,
            "remote_ids": list(self.remote_ids),
            "url": self.url,
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class ReviewFinding:
    """One structured AutoReview finding, shaped like ``atlas.review.engine`` findings."""

    file: str
    line: int
    severity: str
    title: str
    explanation: str
    evidence: str = ""
    suggested_fix: str = ""
    range: tuple[int, int] | None = None
    rule_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        start, end = (self.range or (self.line, self.line))
        return {
            "file": self.file,
            "line": self.line,
            "range": [int(start), int(end)],
            "severity": self.severity,
            "title": self.title,
            "explanation": self.explanation,
            "evidence": self.evidence,
            "suggested_fix": self.suggested_fix,
        }
