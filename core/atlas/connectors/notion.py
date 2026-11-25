"""Notion connector backend: credentials, search, read, append, create.

The API key lives in the *unified* connector credential lifecycle
(:mod:`atlas.credentials.connector_credentials`) — one document, owner-only
permissions, atomic writes, and a disconnect that erases the secret from disk
and from memory.  The credentials module's contained legacy adoption is the
only reader of the pre-PACK-42 ``ATLAS_NOTION_API_KEY`` slot; this module reads
and writes nothing else.

Every request is sent to the fixed Notion host with redirects disabled, and the
HTTP transport is injectable so tests never need a real workspace.

Notion's API has no "markdown body" primitive. This module converts the small
practical subset the agent needs — headings, paragraphs, bulleted/numbered
lists, to-do items, quotes, code, dividers — in both directions. Unsupported
block types degrade to a single line of their plain text, never to an error.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

import httpx

from atlas.connectors.registry import (
    Connector,
    ConnectorRequestError,
)
from atlas.credentials.connector_credentials import (
    LEGACY_SECRET_NAMES,
    ConnectorCredentialNotConfigured,
    connector_credentials,
)

CONNECTOR_ID = "notion"
#: Legacy slot name, kept only so status payloads can name what was adopted.
NOTION_SECRET_NAME = LEGACY_SECRET_NAMES[CONNECTOR_ID]
NOTION_API_BASE = "https://api.notion.com"
NOTION_VERSION = "2022-06-28"
REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=6.0)
MAX_MARKDOWN_CHARS = 100_000


class NotionAPIError(ConnectorRequestError):
    """One Notion request failed; ``status_code`` is the HTTP/connector status."""

    code = "notion_error"

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            str(detail or "Notion 请求失败"),
            status_code=status_code,
            code=code,
            retryable=retryable,
            connector_id=CONNECTOR_ID,
        )

    @property
    def detail(self) -> str:
        return str(self)


class NotionResponse(Protocol):
    status_code: int
    text: str

    def json(self) -> Any: ...


HttpFn = Any


def _credential_error(detail: str) -> NotionAPIError:
    return NotionAPIError(503, detail, code="not_configured")


def load_token() -> str | None:
    """Resolve the connector key through the unified credential lifecycle."""
    return connector_credentials().load(CONNECTOR_ID)


def save_token(value: str) -> None:
    """Bind (or rotate) the Notion integration token."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("Notion API key must not be empty")
    connector_credentials().save(
        CONNECTOR_ID,
        text,
        display_name="Notion",
        auth_kind="token",
        scopes=("search", "pages.read", "pages.write"),
        metadata={"provider": "notion", "endpoint": NOTION_API_BASE},
    )


def delete_token() -> bool:
    """Erase the Notion credential from disk and memory."""
    report = connector_credentials().disconnect(CONNECTOR_ID, adopt_legacy=True)
    return bool(report.record_removed or report.credential_ref)


def credential_status() -> dict[str, Any]:
    """Configured state without the key; ``key_hint`` is a masked tail."""
    binding = connector_credentials().describe(CONNECTOR_ID)
    if binding is None or not binding.configured:
        return {"configured": False, "key_hint": "", "secret_name": NOTION_SECRET_NAME}
    masked = binding.masked or ""
    tail = masked[-4:] if len(masked) >= 4 else "***"
    return {"configured": True, "key_hint": f"…{tail}", "secret_name": NOTION_SECRET_NAME}


def _safe_message(value: Any) -> str:
    text = str(value or "Notion 请求失败").strip()
    return text[:500] or "Notion 请求失败"


def _plain_text(rich: Any) -> str:
    if not isinstance(rich, list):
        return ""
    return "".join(
        str(item.get("plain_text") or item.get("text", {}).get("content") or "")
        for item in rich if isinstance(item, dict)
    )


def _heading(level: int, text: str) -> str:
    return f"{'#' * max(1, min(3, level))} {text}".rstrip()


def block_to_markdown(block: dict[str, Any]) -> str:
    """One API block object → one markdown line (or ``""`` for empty media)."""
    kind = str(block.get("type") or "")
    payload = block.get(kind) if isinstance(block.get(kind), dict) else {}
    text = _plain_text(payload.get("rich_text"))
    if kind == "paragraph":
        return text
    if kind == "heading_1":
        return _heading(1, text)
    if kind == "heading_2":
        return _heading(2, text)
    if kind == "heading_3":
        return _heading(3, text)
    if kind == "bulleted_list_item":
        return f"- {text}"
    if kind == "numbered_list_item":
        return f"1. {text}"
    if kind == "to_do":
        mark = "x" if payload.get("checked") else " "
        return f"- [{mark}] {text}"
    if kind == "quote":
        return "> " + text
    if kind == "code":
        language = str(payload.get("language") or "")
        return f"```{language}\n{text}\n```"
    if kind == "divider":
        return "---"
    if kind == "child_page":
        return f"[{text or payload.get('title') or '子页面'}](notion-page)"
    if kind == "callout":
        return f"> {text}"
    if kind in {"image", "video", "file", "pdf", "bookmark", "embed"}:
        url = str(payload.get("url") or payload.get("external", {}).get("url") or "")
        caption = _plain_text(payload.get("caption"))
        return f"[{caption or kind}]({url})" if url else ""
    if not text:
        return ""
    return text


def page_title(page: dict[str, Any]) -> str:
    """Best-effort page/database title from the Notion property shape."""
    properties = page.get("properties")
    if isinstance(properties, dict):
        for value in properties.values():
            if isinstance(value, dict) and value.get("type") == "title":
                text = _plain_text(value.get("title"))
                if text:
                    return text
    title = page.get("title")
    if isinstance(title, list):
        text = _plain_text(title)
        if text:
            return text
    return str(page.get("id") or "")


def markdown_to_blocks(markdown: str) -> list[dict[str, Any]]:
    """Convert the supported markdown subset into Notion block objects."""
    text = str(markdown or "")[:MAX_MARKDOWN_CHARS]
    blocks: list[dict[str, Any]] = []
    in_code = False
    code_lines: list[str] = []
    code_language = ""
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if line.strip().startswith("```"):
            if in_code:
                blocks.append({
                    "object": "block", "type": "code",
                    "code": {
                        "rich_text": [{"type": "text", "text": {"content": "\n".join(code_lines)}}],
                        "language": code_language or "plain text",
                    },
                })
                in_code = False
                code_lines = []
                code_language = ""
            else:
                in_code = True
                code_language = line.strip().lstrip("`").strip()
            continue
        if in_code:
            code_lines.append(raw_line)
            continue
        if not line.strip():
            continue
        heading = 0
        while heading < 3 and line.startswith("#" * (heading + 1) + " "):
            heading += 1
        if heading:
            blocks.append({
                "object": "block", "type": f"heading_{heading}",
                f"heading_{heading}": {
                    "rich_text": [{
                        "type": "text",
                        "text": {"content": line[heading + 1:].strip()},
                    }],
                },
            })
            continue
        if line.startswith("- [ ] ") or line.startswith("- [x] ") or line.startswith("- [X] "):
            checked = line[3].casefold() == "x"
            blocks.append({
                "object": "block", "type": "to_do",
                "to_do": {
                    "rich_text": [{"type": "text", "text": {"content": line[6:].strip()}}],
                    "checked": checked,
                },
            })
            continue
        if line.startswith("- ") or line.startswith("* "):
            blocks.append({
                "object": "block", "type": "bulleted_list_item",
                "bulleted_list_item": {
                    "rich_text": [{"type": "text", "text": {"content": line[2:].strip()}}],
                },
            })
            continue
        numbered_prefixes = tuple(f"{index}. " for index in range(1, 10))
        if line.lstrip().startswith(numbered_prefixes):
            content = line.lstrip().split(". ", 1)[1].strip()
            blocks.append({
                "object": "block", "type": "numbered_list_item",
                "numbered_list_item": {
                    "rich_text": [{"type": "text", "text": {"content": content}}],
                },
            })
            continue
        if line.startswith("> "):
            blocks.append({
                "object": "block", "type": "quote",
                "quote": {"rich_text": [{"type": "text", "text": {"content": line[2:].strip()}}]},
            })
            continue
        if line.strip() == "---":
            blocks.append({"object": "block", "type": "divider", "divider": {}})
            continue
        blocks.append({
            "object": "block", "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": line}}]},
        })
    if in_code and code_lines:
        blocks.append({
            "object": "block", "type": "code",
            "code": {
                "rich_text": [{"type": "text", "text": {"content": "\n".join(code_lines)}}],
                "language": code_language or "plain text",
            },
        })
    return blocks[:100]


class NotionClient:
    """Fixed-host Notion API client with an injectable transport."""

    def __init__(
        self,
        token: str,
        *,
        http: HttpFn | None = None,
        base_url: str = NOTION_API_BASE,
    ) -> None:
        if not str(token or "").strip():
            raise _credential_error("Notion API key is not configured")
        self._token = str(token).strip()
        self._http = http
        self._base_url = base_url.rstrip("/")

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self._base_url}{path}"
        try:
            if self._http is not None:
                response = self._http(method, url, self.headers, body, params)
                if hasattr(response, "__await__"):
                    response = await response
            else:
                async with httpx.AsyncClient(
                    timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False,
                ) as client:
                    response = await client.request(
                        method, url, headers=self.headers, json=body, params=params,
                    )
        except NotionAPIError:
            raise
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise NotionAPIError(504, "Notion 请求超时。") from exc
        except (httpx.RequestError, OSError) as exc:
            raise NotionAPIError(502, f"Notion 网络错误：{type(exc).__name__}") from exc
        status = int(getattr(response, "status_code", 500) or 500)
        payload: Any = None
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError):
            payload = None
        if status >= 400:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message") or payload.get("code") or "")
            if not message:
                message = _safe_message(getattr(response, "text", ""))
            if status in {401, 403}:
                raise NotionAPIError(502, "Notion API key 无效或没有权限。")
            raise NotionAPIError(502, message)
        return payload if payload is not None else {}

    async def search(self, query: str, *, page_size: int = 20) -> dict[str, Any]:
        """Search pages and data sources visible to the integration."""
        size = max(1, min(100, int(page_size)))
        payload = await self._request(
            "POST", "/v1/search", body={"query": str(query or ""), "page_size": size},
        )
        results = payload.get("results") if isinstance(payload, dict) else []
        items: list[dict[str, Any]] = []
        for row in results if isinstance(results, list) else []:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("object") or "")
            items.append({
                "id": str(row.get("id") or ""),
                "object": kind,
                "title": page_title(row) if kind == "page" else str(row.get("title") or ""),
                "url": str(row.get("url") or ""),
                "last_edited_time": str(row.get("last_edited_time") or ""),
            })
        return {"query": query, "count": len(items), "results": items}

    async def read_page(self, page_id: str, *, max_blocks: int = 200) -> dict[str, Any]:
        """Read one page's metadata and children as markdown."""
        identifier = str(page_id or "").strip()
        if not identifier:
            raise NotionAPIError(400, "page_id is required")
        page = await self._request("GET", f"/v1/pages/{identifier}")
        blocks = await self.read_blocks(identifier, max_blocks=max_blocks)
        return {
            "id": identifier,
            "title": page_title(page if isinstance(page, dict) else {}),
            "url": str(page.get("url") or "") if isinstance(page, dict) else "",
            "last_edited_time": str(page.get("last_edited_time") or "")
            if isinstance(page, dict) else "",
            "markdown": blocks["markdown"],
            "block_count": blocks["block_count"],
            "has_more": blocks["has_more"],
        }

    async def read_blocks(self, block_id: str, *, max_blocks: int = 200) -> dict[str, Any]:
        """Read a block tree's direct children as markdown (one page of results)."""
        identifier = str(block_id or "").strip()
        if not identifier:
            raise NotionAPIError(400, "block_id is required")
        limit = max(1, min(500, int(max_blocks)))
        payload = await self._request(
            "GET", f"/v1/blocks/{identifier}/children",
            params={"page_size": min(100, limit)},
        )
        rows = payload.get("results") if isinstance(payload, dict) else []
        lines = [block_to_markdown(row) for row in rows if isinstance(row, dict)]
        markdown = "\n".join(line for line in lines if line).strip()
        return {
            "block_id": identifier,
            "block_count": len(rows) if isinstance(rows, list) else 0,
            "markdown": markdown,
            "has_more": bool(payload.get("has_more")) if isinstance(payload, dict) else False,
        }

    async def append_markdown(self, block_id: str, markdown: str) -> dict[str, Any]:
        """Append markdown-converted blocks under a page or block."""
        identifier = str(block_id or "").strip()
        if not identifier:
            raise NotionAPIError(400, "block_id is required")
        blocks = markdown_to_blocks(markdown)
        if not blocks:
            raise NotionAPIError(400, "markdown produced no blocks")
        payload = await self._request(
            "PATCH", f"/v1/blocks/{identifier}/children",
            body={"children": blocks[:100]},
        )
        rows = payload.get("results") if isinstance(payload, dict) else []
        return {
            "block_id": identifier,
            "appended": len(rows) if isinstance(rows, list) else len(blocks),
        }

    async def create_page(
        self,
        parent_id: str,
        title: str,
        markdown: str = "",
        *,
        parent_kind: str = "page_id",
    ) -> dict[str, Any]:
        """Create a page under a page or data-source parent."""
        parent = str(parent_id or "").strip()
        name = str(title or "").strip()
        if not parent or not name:
            raise NotionAPIError(400, "parent_id and title are required")
        if parent_kind not in {"page_id", "data_source_id", "database_id"}:
            raise NotionAPIError(400, f"unsupported parent_kind: {parent_kind}")
        body: dict[str, Any] = {
            "parent": {parent_kind: parent},
            "properties": {
                "title": {"title": [{"type": "text", "text": {"content": name[:200]}}]},
            },
        }
        blocks = markdown_to_blocks(markdown)
        if blocks:
            body["children"] = blocks[:100]
        payload = await self._request("POST", "/v1/pages", body=body)
        page = payload if isinstance(payload, dict) else {}
        return {
            "id": str(page.get("id") or ""),
            "url": str(page.get("url") or ""),
            "title": name,
        }

    async def health(self) -> dict[str, Any]:
        """One cheap call proving the key is accepted."""
        payload = await self._request(
            "POST", "/v1/search", body={"query": "", "page_size": 1},
        )
        results = payload.get("results") if isinstance(payload, dict) else []
        return {
            "ok": True,
            "configured": True,
            "result_count": len(results) if isinstance(results, list) else 0,
        }


def client_from_store(
    *, workspace: str = "", profile: str = "default",
    http: HttpFn | None = None, base_url: str | None = None,
) -> NotionClient:
    """Build a client from the unified store or raise a typed connector error."""
    try:
        token = connector_credentials().require(
            CONNECTOR_ID, workspace=workspace, profile=profile,
        )
    except ConnectorCredentialNotConfigured as exc:
        raise _credential_error(
            "Notion 尚未配置。请在设置 → 集成中填入 API key（保存到系统凭据库）。"
        ) from exc
    return NotionClient(
        token, http=http, base_url=str(base_url or NOTION_API_BASE),
    )


class NotionConnector(Connector):
    """Registry entry for Notion's REST API."""

    id = CONNECTOR_ID
    display_name = "Notion"
    auth_kind = "token"
    description = "本机保存 integration token；搜索、读取与写入 Notion 页面。"
    capabilities = ("search", "pages.read", "pages.write")
    default_endpoint = NOTION_API_BASE
    READ_OPERATIONS = {"search": "search", "page": "read_page", "blocks": "read_blocks"}
    timeout_seconds = 20.0

    def build_client(self, credential: str, *, http: HttpFn | None = None,
                     endpoint: str | None = None) -> NotionClient:
        return NotionClient(
            credential, http=http, base_url=str(endpoint or NOTION_API_BASE),
        )

    async def verify_credential(self, credential: str, *, http: HttpFn | None = None,
                                endpoint: str | None = None) -> dict[str, Any]:
        return await self.build_client(credential, http=http, endpoint=endpoint).health()

    async def health(self, client: NotionClient) -> dict[str, Any]:
        return await client.health()


def dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)
