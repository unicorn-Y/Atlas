"""Import a DeepSeek chat export (``deepseek_data-*.zip``) as Atlas sessions.

Ported from DSH ``packages/experimental/deepseek-chat-import`` (rc.5
``9c2670d3``, unchanged in master ``2e39e704``). The export is a ZIP with three
kinds of entries::

    manifest.json                  {"export_format_version": 3}
    chat_session_index.json        [{id, inserted_at, updated_at, title?, ...}]
    chat_sessions/{id}.json        one conversation and its complete message tree
    chat_sessions/{id}_files/...   images the conversation references

Every imported conversation becomes one Atlas session: the branch named by
``current_message_id`` (else the greatest message id), its original title and
times, its reasoning, its web-search and page-open records as ``web_search`` /
``web_fetch`` tool calls, and its images. Replies the original site withdrew,
failed, answered with a server template, or left empty are recorded as an
``import_error`` row that is excluded from the model projection; a conversation
whose every question was withdrawn is skipped.

Deliberate adaptations to Atlas (each is observable, never silent):

* The DSH step log splits one reply into several steps whenever a tool stage
  changes. Atlas' transcript is a message list, so one reply becomes one
  assistant message carrying all its text plus its tool calls, followed by the
  tool results — the same information in a shape the kernel's alternation
  repair accepts.
* Exported non-image files carry no bytes in the archive. DSH renders a
  synthetic file card; Atlas has no attachment reference without bytes, so the
  message text names the file and its declared size instead.
* Images are stored through :func:`atlas.engine.session_sync.persist_session_attachments`:
  the importer feeds data URLs and the existing writer converts them into
  ``atlas-attachment://<sha256>`` refs (with the SHA-256 in the file name), so
  re-importing the same export reuses the stored bytes.
* An image the archive does not carry (or whose extension is unsupported)
  degrades to the same text note rather than a dangling reference.
* Import writes sessions through the existing SessionDB: one conversation is
  one transaction, and a conversation that fails to convert is reported in
  ``skipped`` without stopping the rest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

log = logging.getLogger("atlas.runtime.deepseek_import")

SUPPORTED_EXPORT_FORMAT_VERSION = 3
MANIFEST_ENTRY = "manifest.json"
INDEX_ENTRY = "chat_session_index.json"
CONVERSATION_PREFIX = "chat_sessions/"
MAX_SESSIONS = 1000
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_ENTRY_BYTES = 256 * 1024 * 1024
MAX_TITLE_BYTES = 80
MAX_ENTRIES = 20_000
#: The share of a reply that a single web page notice may occupy in the transcript.
FETCH_OUTPUT_CHARS = 4_000
#: Imported replies carry their provider/model provenance on the assistant row.
IMPORTED_MODEL_SOURCE = "deepseek-chat-export"

IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

UNFINISHED_STATUS_CODES = {
    "FAILED": "DEEPSEEK_EXPORT_FAILED",
    "TIMEOUT": "DEEPSEEK_EXPORT_TIMEOUT",
    "CONTEXT_LENGTH_EXCEEDED": "DEEPSEEK_EXPORT_CONTEXT_LENGTH_EXCEEDED",
    "INCOMPLETE": "DEEPSEEK_EXPORT_INCOMPLETE",
    "WIP": "DEEPSEEK_EXPORT_WIP",
}

FAILURE_REASONS = frozenset({
    "too-large",
    "unreadable-archive",
    "missing-manifest",
    "missing-index",
    "unsupported-version",
    "no-conversations",
    "workspace-not-found",
    "busy",
})


class ExportSourceError(Exception):
    """The upload cannot be imported as a whole; ``reason`` is user-facing."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class ExportEntryError(Exception):
    """One archive entry is oversized or damaged."""

    def __init__(self, message: str, *, oversized: bool = False) -> None:
        super().__init__(message)
        self.oversized = oversized


class ExportConversationError(Exception):
    """One conversation tree cannot be imported; the message names the defect."""


@dataclass(frozen=True)
class ImportLimits:
    max_sessions: int = MAX_SESSIONS
    max_upload_bytes: int = MAX_UPLOAD_BYTES
    max_entry_bytes: int = MAX_ENTRY_BYTES
    max_title_bytes: int = MAX_TITLE_BYTES

    @classmethod
    def from_config(cls, raw: Mapping[str, Any] | None = None) -> "ImportLimits":
        raw = raw if isinstance(raw, Mapping) else {}

        def _bound(name: str, default: int) -> int:
            try:
                value = int(raw.get(name, default))
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        return cls(
            max_sessions=_bound("max_sessions", MAX_SESSIONS),
            max_upload_bytes=_bound("max_upload_bytes", MAX_UPLOAD_BYTES),
            max_entry_bytes=_bound("max_entry_bytes", MAX_ENTRY_BYTES),
            max_title_bytes=_bound("max_title_bytes", MAX_TITLE_BYTES),
        )


# --- timestamps, titles -------------------------------------------------------


def parse_export_time(value: Any) -> float | None:
    """Parse an export timestamp (RFC 3339 UTC) into epoch seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        from datetime import timezone

        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def normalize_title(value: Any, max_title_bytes: int = MAX_TITLE_BYTES) -> str | None:
    """Collapse whitespace, trim, and truncate to *max_title_bytes* UTF-8 bytes."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if not text:
        return None
    encoded = text.encode("utf-8")
    if len(encoded) <= max_title_bytes:
        return text
    cut = encoded[:max_title_bytes]
    while cut:
        try:
            return cut.decode("utf-8").rstrip()
        except UnicodeDecodeError:
            cut = cut[:-1]
    return None


# --- archive ------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    name: str
    size: int
    compression: int


class ExportArchive:
    """A read-only ZIP view that inflates only the entries it needs."""

    def __init__(self, archive: zipfile.ZipFile, limits: ImportLimits) -> None:
        self._zip = archive
        self._limits = limits
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            archive.close()
            raise ExportSourceError("too-large", "the archive has too many entries")
        self._infos: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            if info.filename in self._infos:
                archive.close()
                raise ExportSourceError(
                    "unreadable-archive",
                    f"the archive has more than one entry named {info.filename}",
                )
            self._infos[info.filename] = info

    def close(self) -> None:
        self._zip.close()

    def __enter__(self) -> "ExportArchive":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def names(self) -> Iterable[str]:
        return self._infos.keys()

    def info(self, name: str) -> _Entry | None:
        info = self._infos.get(name)
        if info is None:
            return None
        return _Entry(name=name, size=info.file_size, compression=info.compress_type)

    def read(self, name: str) -> bytes | None:
        info = self._infos.get(name)
        if info is None:
            return None
        if info.file_size > self._limits.max_entry_bytes:
            raise ExportEntryError(
                f"entry {name} declares {info.file_size} bytes, over the per-entry limit",
                oversized=True,
            )
        try:
            with self._zip.open(info, "r") as stream:
                payload = stream.read(self._limits.max_entry_bytes + 1)
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as exc:
            raise ExportEntryError(f"entry {name} could not be read: {exc}") from exc
        if len(payload) > self._limits.max_entry_bytes:
            raise ExportEntryError(
                f"entry {name} inflates past the per-entry limit", oversized=True,
            )
        return payload


def open_archive(source: Any, limits: ImportLimits) -> ExportArchive:
    """Open an archive from a path/binary stream, spooling uploads to a temp file."""
    try:
        if isinstance(source, (bytes, bytearray, memoryview)):
            if len(source) > limits.max_upload_bytes:
                raise ExportSourceError("too-large", "the export is larger than the upload limit")
            handle = tempfile.TemporaryFile()
            handle.write(bytes(source))
            handle.seek(0)
            archive = zipfile.ZipFile(handle)
            return ExportArchive(archive, limits)
        if isinstance(source, (str, Path)):
            path = Path(source).expanduser()
            if path.stat().st_size > limits.max_upload_bytes:
                raise ExportSourceError("too-large", "the export is larger than the upload limit")
            return ExportArchive(zipfile.ZipFile(path, "r"), limits)
        if hasattr(source, "read"):
            handle = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
            total = 0
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limits.max_upload_bytes:
                    handle.close()
                    raise ExportSourceError("too-large", "the export is larger than the upload limit")
                handle.write(chunk)
            handle.seek(0)
            return ExportArchive(zipfile.ZipFile(handle), limits)
    except ExportSourceError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise ExportSourceError("unreadable-archive", f"the upload is not a readable ZIP archive: {exc}") from exc
    raise ExportSourceError("unreadable-archive", "unsupported upload source")


def _parse_json(payload: bytes, reason: str, message: str) -> Any:
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportSourceError(reason, message) from exc


def _read_metadata(archive: ExportArchive, name: str, missing: str, damaged: str) -> bytes:
    try:
        payload = archive.read(name)
    except ExportEntryError as exc:
        raise ExportSourceError("too-large" if exc.oversized else damaged, str(exc)) from exc
    if payload is None:
        raise ExportSourceError(missing, f"the archive has no {name}")
    return payload


@dataclass(frozen=True)
class _RankedRow:
    id: str
    inserted_at: float
    updated_at: float


def parse_index(payload: bytes) -> list[_RankedRow]:
    """Distinct conversations, most recently updated first."""
    data = _parse_json(payload, "missing-index", "the archive has no readable chat_session_index.json")
    if not isinstance(data, list):
        raise ExportSourceError("missing-index", "chat_session_index.json is not a list")
    rows: dict[str, _RankedRow] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        inserted = parse_export_time(item.get("inserted_at"))
        updated = parse_export_time(item.get("updated_at")) or inserted
        if not isinstance(identifier, str) or not identifier or inserted is None or updated is None:
            continue
        rows.setdefault(identifier, _RankedRow(identifier, inserted, updated))
    if not rows:
        raise ExportSourceError("no-conversations", "the export contains no importable conversation")
    return sorted(rows.values(), key=lambda row: (-row.updated_at, -row.inserted_at, row.id))


def conversation_entry(conversation_id: str) -> str:
    return f"{CONVERSATION_PREFIX}{conversation_id}.json"


def image_entries(archive: ExportArchive, conversation_id: str) -> dict[str, str]:
    """Map image file ids to archive entries for one conversation."""
    prefix = f"{CONVERSATION_PREFIX}{conversation_id}_files/"
    found: dict[str, str] = {}
    for name in archive.names():
        if not name.startswith(prefix) or name.endswith("/"):
            continue
        leaf = name[len(prefix):]
        if "/" in leaf:
            continue
        file_id = leaf.split("_", 1)[0]
        found[leaf] = name
        found.setdefault(file_id, name)
    return found


# --- conversation conversion --------------------------------------------------


_FRAGMENT_TEXT = {"REQUEST", "RESPONSE", "THINK", "TEMPLATE_RESPONSE", "TIP"}


def _fragments(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    fragments = message.get("fragments")
    return [item for item in fragments if isinstance(item, dict)] if isinstance(fragments, list) else []


def select_branch(file: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The root-to-leaf branch named by ``current_message_id`` (else the greatest id)."""
    messages = file.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ExportConversationError("conversation has no messages")
    by_id: dict[int, dict[str, Any]] = {}
    newest: dict[str, Any] | None = None
    for item in messages:
        if not isinstance(item, dict):
            raise ExportConversationError("conversation has a malformed message")
        identifier = item.get("id")
        if not isinstance(identifier, int) or identifier < 0:
            raise ExportConversationError("conversation has a message without a numeric id")
        if identifier in by_id:
            raise ExportConversationError(f"duplicate message id {identifier}")
        by_id[identifier] = item
        if newest is None or identifier > int(newest["id"]):
            newest = item
    if newest is None:
        raise ExportConversationError("conversation has no messages")
    current = file.get("current_message_id")
    selected = by_id.get(current) if isinstance(current, int) else None
    chain: list[dict[str, Any]] = []
    node: dict[str, Any] = selected or newest
    while True:
        if len(chain) == len(by_id):
            raise ExportConversationError(f"message {node.get('id')} is part of a parent cycle")
        chain.append(node)
        parent = node.get("parent_id")
        if parent is None:
            break
        if not isinstance(parent, int) or parent not in by_id:
            raise ExportConversationError(f"message parent {parent} does not exist")
        node = by_id[parent]
    chain.reverse()
    return chain


def _search_result_text(results: Iterable[Any]) -> str:
    lines = []
    for result in results:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        title = str(result.get("title") or "").strip()
        snippet = str(result.get("snippet") or "").strip()
        published = str(result.get("published_at") or "").strip()
        if not (url or title):
            continue
        head = f"- {title or url} ({url})" if url else f"- {title}"
        if published:
            head += f" [{published}]"
        lines.append(head + (f"\n  {snippet}" if snippet else ""))
    return "\n".join(lines) if lines else "The export records no sources for this search."


def _link_lines(results: Iterable[Any]) -> str | None:
    lines = []
    for result in results:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        title = str(result.get("title") or "").strip()
        if url:
            lines.append(f"[{title or url}]({url})")
        elif title:
            lines.append(title)
    return "\n".join(lines) if lines else None


def _file_note(file: Mapping[str, Any]) -> str | None:
    name = str(file.get("file_name") or "").strip()
    if not name:
        return None
    try:
        size = int(file.get("file_size") or 0)
    except (TypeError, ValueError):
        size = 0
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].strip() or "file"
    return f"[附件：{leaf}，{max(0, size)} 字节；导出中未包含文件内容]"


def _image_block(
    file: Mapping[str, Any], images: Mapping[str, str], archive: ExportArchive,
) -> dict[str, Any] | None:
    """A data-URL image block for a stored export image, or ``None`` when it is absent."""
    export_path = str(file.get("export_path") or "")
    if not export_path:
        return None
    entry = images.get(export_path) or images.get(PurePosixPath(export_path).name)
    if entry is None:
        return None
    suffix = PurePosixPath(export_path).suffix.lower()
    media_type = IMAGE_MEDIA_TYPES.get(suffix)
    if media_type is None:
        return None
    try:
        payload = archive.read(entry)
    except ExportEntryError:
        return None
    if not payload:
        return None
    import base64

    return {"type": "image_url", "image_url": {
        "url": f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}",
        "media_type": media_type,
    }}


def _user_content(
    message: Mapping[str, Any], images: Mapping[str, str], archive: ExportArchive,
) -> tuple[list[dict[str, Any]], str]:
    blocks: list[dict[str, Any]] = []
    lines: list[str] = []
    for fragment in _fragments(message):
        kind = fragment.get("type")
        if kind == "REQUEST" and isinstance(fragment.get("content"), str):
            lines.append(fragment["content"])
        elif kind == "FILE":
            files = fragment.get("files")
            if not isinstance(files, list):
                continue
            for file in files:
                if not isinstance(file, dict):
                    continue
                image = _image_block(file, images, archive) if file.get("is_image") else None
                if image is not None:
                    blocks.append(image)
                    continue
                note = _file_note(file)
                if note:
                    lines.append(note)
    text = "\n".join(line for line in lines if line)
    if text.strip():
        blocks.append({"type": "text", "text": text})
    return blocks, text


@dataclass
class _Reply:
    text_blocks: list[str]
    reasoning: list[str]
    calls: list[dict[str, Any]]
    error: dict[str, Any] | None


def _reply(message: Mapping[str, Any]) -> _Reply:
    """Map one ASSISTANT message to text/reasoning/calls, or to an exclusion reason."""
    text_blocks: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    template: str | None = None
    for fragment in _fragments(message):
        kind = fragment.get("type")
        if kind == "RESPONSE":
            content = fragment.get("content")
            if isinstance(content, str) and content:
                text_blocks.append(content)
        elif kind == "THINK":
            content = fragment.get("content")
            if isinstance(content, str) and content:
                reasoning.append(content)
        elif kind == "TEMPLATE_RESPONSE":
            content = fragment.get("content")
            if isinstance(content, str) and template is None:
                template = content
        elif kind == "TOOL_SEARCH":
            status = str(fragment.get("status") or "FINISHED")
            if status == "WIP":
                continue
            queries = [q for q in fragment.get("queries") or [] if isinstance(q, str) and q.strip()]
            if status != "FAILED" and not queries:
                continue
            calls.append({
                "name": "web_search",
                "arguments": {"queries": queries},
                "result": ("Error: the export records this search as failed." if status == "FAILED"
                           else _search_result_text(fragment.get("results") or [])),
                "is_error": status == "FAILED",
            })
        elif kind == "TOOL_OPEN":
            status = str(fragment.get("status") or "FINISHED")
            url = str(fragment.get("url") or "").strip()
            if status == "WIP" or not url:
                continue
            title = str(fragment.get("title") or "").strip()
            notice = f"Fetched page: {title or url} ({url})"
            calls.append({
                "name": "web_fetch",
                "arguments": {"url": url},
                "result": notice[:FETCH_OUTPUT_CHARS],
                "is_error": False,
            })
        elif kind == "READ_LINK":
            lines = _link_lines(fragment.get("results") or [])
            if lines:
                text_blocks.append(lines)
        # Records the site never shows (page find, image search, partial read,
        # tip, a second REQUEST/FILE envelope) leave no trace in the reply.

    status = str(message.get("status") or "")
    error: dict[str, Any] | None = None
    if template is not None:
        error = {"code": "DEEPSEEK_EXPORT_TEMPLATE_RESPONSE", "message": template}
    elif status != "FINISHED":
        error = {
            "code": UNFINISHED_STATUS_CODES.get(status, "DEEPSEEK_EXPORT_UNFINISHED_REPLY"),
            "message": f"The original reply ended with status {status!r} and is excluded from the model context.",
        }
    elif not text_blocks and not reasoning and not calls:
        error = {"code": "DEEPSEEK_EXPORT_EMPTY_REPLY",
                 "message": "The original reply has no importable content."}
    return _Reply(text_blocks, reasoning, calls, error)


@dataclass
class _Turn:
    user: dict[str, Any]
    reply: dict[str, Any] | None


def convert_conversation(
    file: Mapping[str, Any], *, images: Mapping[str, str], archive: ExportArchive,
    max_title_bytes: int = MAX_TITLE_BYTES,
) -> tuple[str | None, list[_Turn]]:
    """Branch selection plus turn pairing; raises when nothing importable remains."""
    chain = select_branch(file)
    turns: list[_Turn] = []
    withdrawn = 0
    index = 0
    while index < len(chain):
        message = chain[index]
        index += 1
        if message.get("role") != "USER":
            continue
        reply = chain[index] if index < len(chain) and chain[index].get("role") == "ASSISTANT" else None
        if reply is not None:
            index += 1
        if reply is not None and str(reply.get("status") or "") == "CONTENT_FILTER":
            withdrawn += 1
            continue
        turns.append(_Turn(message, reply))
    if not turns:
        raise ExportConversationError(
            "every question of the conversation was withdrawn by content filtering"
            if withdrawn else "conversation has no user message"
        )
    return normalize_title(file.get("title"), max_title_bytes), turns


# --- writing ------------------------------------------------------------------


def _new_session_id() -> str:
    from atlas.engine.state.atlas_state_ids import new_session_id

    return new_session_id()


def _tool_call_id(session_id: str, index: int, conversation_id: str) -> str:
    digest = hashlib.sha256(f"{IMPORTED_MODEL_SOURCE}:{conversation_id}:{index}".encode()).hexdigest()
    return f"call_export_{digest[:24]}"


def _message_rows(
    session_id: str, conversation_id: str, turns: Iterable[_Turn],
    *, images: Mapping[str, str], archive: ExportArchive,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    call_index = 0
    for turn in turns:
        user = turn.user
        content, _text = _user_content(user, images, archive)
        if not content:
            content = [{"type": "text", "text": ""}]
        user_time = parse_export_time(user.get("inserted_at"))
        rows.append({
            "role": "user",
            "content": content,
            "timestamp": user_time,
            "display_metadata": {"deepseek_export": {"conversation": conversation_id,
                                                     "message_id": user.get("id")}},
        })
        reply = turn.reply
        reply_time = parse_export_time(reply.get("inserted_at")) if reply is not None else None
        if reply is None:
            rows.append({
                "role": "assistant", "content": "",
                "finish_reason": "error", "display_kind": "import_error",
                "timestamp": user_time,
                "display_metadata": {"deepseek_export": {
                    "conversation": conversation_id, "status": "MISSING",
                    "error": {"code": "DEEPSEEK_EXPORT_NO_REPLY",
                              "message": "The export contains no reply to this message."},
                }},
            })
            continue
        mapped = _reply(reply)
        if mapped.error is not None:
            rows.append({
                "role": "assistant", "content": "",
                "finish_reason": "error", "display_kind": "import_error",
                "timestamp": reply_time,
                "display_metadata": {"deepseek_export": {
                    "conversation": conversation_id, "status": reply.get("status"),
                    "error": mapped.error,
                }},
            })
            continue
        text = "\n\n".join(block for block in mapped.text_blocks if block)
        tool_calls = []
        for call in mapped.calls:
            call_index += 1
            tool_calls.append({
                "id": _tool_call_id(session_id, call_index, conversation_id),
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                },
            })
        assistant: dict[str, Any] = {
            "role": "assistant", "content": text or "",
            "timestamp": reply_time,
            "finish_reason": "stop",
            "display_metadata": {"deepseek_export": {"conversation": conversation_id,
                                                     "status": reply.get("status"),
                                                     "model": IMPORTED_MODEL_SOURCE}},
        }
        if mapped.reasoning:
            assistant["reasoning"] = "\n\n".join(mapped.reasoning)
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        rows.append(assistant)
        for call, mapped_call in zip(tool_calls, mapped.calls):
            rows.append({
                "role": "tool",
                "content": mapped_call["result"],
                "tool_call_id": call["id"],
                "tool_name": call["function"]["name"],
                "timestamp": reply_time,
                "display_metadata": {"deepseek_export": {"conversation": conversation_id}},
            })
    return rows


def _create_session(
    home: Path, session_id: str, *, title: str | None, workspace: Path | None,
    conversation_id: str,
) -> None:
    from atlas.engine.session_sync import _open_db

    origin = {
        "kind": "deepseek-chat-export",
        "conversation_id": conversation_id,
    }
    with _open_db(home) as db:
        db.create_session(
            session_id, IMPORTED_MODEL_SOURCE,
            display_name=title,
            cwd=str(workspace) if workspace is not None else None,
            origin_json=json.dumps(origin, ensure_ascii=False),
        )


def _mark_ended(home: Path, session_id: str, ended_at: float | None) -> None:
    """Close the imported session so it never reads as a live run."""
    from atlas.engine.session_sync import _open_db

    try:
        with _open_db(home) as db:
            db._write_sql(  # one column, imported rows only, no transcript effect
                "UPDATE sessions SET ended_at=COALESCE(ended_at, ?), end_reason=COALESCE(end_reason, 'imported') "
                "WHERE id=?", (ended_at, session_id),
            )
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        log.debug("deepseek_import.mark_ended_failed", error=str(exc))


def import_deepseek_export(
    source: Any,
    *,
    home: Path | str,
    workspace: Path | str | None = None,
    limits: ImportLimits | None = None,
    project_attach: Any = None,
) -> dict[str, Any]:
    """Import one export archive; returns the DSH-shaped summary.

    ``home`` is the SessionDB home (``<DATA_ROOT>/engine``). ``workspace`` is the
    directory the sessions belong to; ``project_attach`` is an optional
    callable ``(project_id, session_id) -> None`` invoked for each imported
    session when the caller chose a project.
    """
    limits = limits or ImportLimits()
    home_path = Path(home).expanduser().resolve()
    workspace_path = Path(workspace).expanduser().resolve() if workspace is not None else None
    imported: list[tuple[str, int, str | None]] = []
    skipped: list[dict[str, Any]] = []

    with open_archive(source, limits) as archive:
        manifest = _read_metadata(archive, MANIFEST_ENTRY, "missing-manifest", "unreadable-archive")
        data = _parse_json(manifest, "unreadable-archive", "manifest.json is not valid JSON")
        version = data.get("export_format_version") if isinstance(data, dict) else None
        if version != SUPPORTED_EXPORT_FORMAT_VERSION:
            raise ExportSourceError(
                "unsupported-version",
                f"manifest.json must declare export_format_version {SUPPORTED_EXPORT_FORMAT_VERSION}",
            )
        index = _read_metadata(archive, INDEX_ENTRY, "missing-index", "missing-index")
        ranked = parse_index(index)
        chosen = ranked[: max(0, min(limits.max_sessions, len(ranked)))]
        next_index = len(chosen)

        def _attempt(row: _RankedRow, rank: int) -> bool:
            entry = conversation_entry(row.id)
            try:
                payload = archive.read(entry)
                if payload is None:
                    raise ExportEntryError(f"the export has no {entry}")
                file = _parse_json(payload, "unreadable-archive", f"{entry} is not valid JSON")
                if not isinstance(file, dict):
                    raise ExportConversationError(f"{entry} is not a conversation object")
                images = image_entries(archive, row.id)
                title, turns = convert_conversation(
                    file, images=images, archive=archive, max_title_bytes=limits.max_title_bytes,
                )
                session_id = _new_session_id()
                rows = _message_rows(
                    session_id, row.id, turns, images=images, archive=archive,
                )
                from atlas.engine.session_sync import append_session_messages, persist_session_attachments

                for message in rows:
                    content = message.get("content")
                    if isinstance(content, list):
                        message["content"] = persist_session_attachments(home_path, session_id, content)
                created = parse_export_time(file.get("inserted_at")) or row.inserted_at
                _create_session(
                    home_path, session_id, title=title, workspace=workspace_path,
                    conversation_id=row.id,
                )
                append_session_messages(home_path, session_id, rows)
                _mark_ended(home_path, session_id, rows[-1].get("timestamp") if rows else created)
                if callable(project_attach):
                    project_attach(session_id)
                imported.append((session_id, rank, title))
                return True
            except (ExportEntryError, ExportConversationError, ExportSourceError) as exc:
                skipped.append({
                    "conversationId": row.id,
                    "title": None,
                    "reason": str(exc),
                })
                return False
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                log.warning("deepseek_import.conversation_failed",
                            conversation=row.id, error=str(exc))
                skipped.append({"conversationId": row.id, "title": None, "reason": str(exc)})
                return False

        outstanding = 0
        for rank, row in enumerate(chosen):
            if not _attempt(row, rank):
                outstanding += 1
        # A failed chosen conversation lets the next older listed one take its place.
        while outstanding > 0 and next_index < len(ranked):
            row = ranked[next_index]
            next_index += 1
            if _attempt(row, next_index - 1):
                outstanding -= 1

    imported.sort(key=lambda item: item[1])
    return {
        "workspace": str(workspace_path) if workspace_path is not None else None,
        "sessionIds": [session_id for session_id, _rank, _title in imported],
        # Atlas adaptation: the sidebar lists ``memory.conversations`` rows, so the
        # caller needs each imported title to create the matching metadata row.
        "sessions": [
            {"id": session_id, "title": title,
             "workspace": str(workspace_path) if workspace_path is not None else None}
            for session_id, _rank, title in imported
        ],
        "conversationCount": len(ranked),
        "omittedByLimit": len(ranked) - next_index,
        "skipped": skipped,
    }


__all__ = [
    "ExportArchive",
    "ExportConversationError",
    "ExportEntryError",
    "ExportSourceError",
    "ImportLimits",
    "SUPPORTED_EXPORT_FORMAT_VERSION",
    "convert_conversation",
    "import_deepseek_export",
    "normalize_title",
    "open_archive",
    "parse_export_time",
    "parse_index",
    "select_branch",
]
