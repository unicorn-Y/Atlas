"""Wire contract for in-conversation generative UI (``::visualize`` documents).

The contract mirrors the desktop Gen UI surface: an assistant reply references
one HTML fragment on an absolute, workspace-scoped path, and the conversation
renders it in a sandboxed card.  The constants below are shared by the
projection, the document loader, the state store and the HTTP router.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# One visualisation fragment is capped at 5 MB.  The limit applies to the file
# on disk so a runaway model cannot wedge the renderer with a giant string.
GEN_UI_HTML_MAX_BYTES = 5_000_000
# Widget state is delivered back to the model; keep it small and bounded.
GEN_UI_STATE_MAX_BYTES = 16 * 1024
GEN_UI_STATE_MAX_ENTRIES = 100
GEN_UI_CONTEXT_MAX_BYTES = 64 * 1024
# Inline card sizing: 240 px initial height, 10 000 px hard ceiling.  The host
# measures the sandboxed document and clamps into this range.
GEN_UI_INLINE_DEFAULT_HEIGHT = 240
GEN_UI_INLINE_MAX_HEIGHT = 10_000
GEN_UI_TITLE_MAX_CHARS = 250
GEN_UI_PATH_MAX_CHARS = 4_096

# Static resources the sandboxed document may load.  Keep in sync with the
# visualize skill documentation; every other origin is blocked by the CSP.
GEN_UI_STATIC_DOMAINS: tuple[str, ...] = (
    "cdnjs.cloudflare.com",
    "esm.sh",
    "cdn.jsdelivr.net",
    "unpkg.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "fonts.bunny.net",
    "zcode.z.ai",
)

# Fragment files are deliberately narrow so a reference can never be confused
# with a project page or a template: lowercase ASCII hyphenated basename.
GEN_UI_FILENAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.html$")
_ABS_WINDOWS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_ABS_POSIX_RE = re.compile(r"^/")


class GenUiError(ValueError):
    """Base class for invalid Gen UI input; carries a stable HTTP hint."""

    status_code = 400


class GenUiPathError(GenUiError):
    """A reference path is malformed or leaves the workspace."""

    status_code = 400


class GenUiNotFoundError(GenUiError):
    """The referenced document does not exist or is not a regular file."""

    status_code = 404


class GenUiTooLargeError(GenUiError):
    """The referenced document exceeds the fragment size limit."""

    status_code = 413


def is_absolute_path(value: str) -> bool:
    """True for POSIX absolute paths and Windows drive / UNC paths."""

    return bool(_ABS_POSIX_RE.match(value) or _ABS_WINDOWS_RE.match(value))


@dataclass(frozen=True)
class GenUiReference:
    """One ``::visualize`` directive decoded from an assistant message."""

    path: str
    title: str | None = None
    mode: str | None = None

    def as_dict(self) -> dict[str, str]:
        payload: dict[str, str] = {"path": self.path}
        if self.title:
            payload["title"] = self.title
        if self.mode:
            payload["mode"] = self.mode
        return payload


@dataclass(frozen=True)
class GenUiDocument:
    """A validated HTML fragment read from the workspace."""

    path: str
    html: str
    size: int

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "html": self.html, "size": self.size}


def validate_reference_payload(payload: Any) -> GenUiReference:
    """Validate one decoded JSON object against the strict reference schema."""

    if not isinstance(payload, dict):
        raise GenUiError("可视化引用必须是 JSON 对象")
    unknown = set(payload) - {"path", "title", "mode"}
    if unknown:
        raise GenUiError(f"可视化引用包含未知字段：{', '.join(sorted(unknown))}")
    path = payload.get("path")
    if not isinstance(path, str):
        raise GenUiError("可视化引用缺少 path")
    path = path.strip()
    if not path or len(path) > GEN_UI_PATH_MAX_CHARS:
        raise GenUiError("可视化路径长度无效")
    if "\0" in path or "\r" in path or "\n" in path:
        raise GenUiError("可视化路径包含非法字符")
    if not is_absolute_path(path):
        raise GenUiError("可视化路径必须是绝对路径")
    segments = re.split(r"[\\/]", path)
    if ".." in segments:
        raise GenUiError("可视化路径不能包含 ..")
    filename = segments[-1] if segments else ""
    if not GEN_UI_FILENAME_RE.match(filename):
        raise GenUiError("可视化文件必须是小写连字符命名的 .html 文件")
    title = payload.get("title")
    if title is not None:
        if not isinstance(title, str):
            raise GenUiError("可视化标题必须是字符串")
        title = title.strip()
        if len(title) > GEN_UI_TITLE_MAX_CHARS:
            raise GenUiError("可视化标题过长")
        title = title or None
    mode = payload.get("mode")
    if mode is not None and mode != "wide":
        raise GenUiError("可视化模式只支持 wide")
    return GenUiReference(path=path, title=title, mode=mode)
