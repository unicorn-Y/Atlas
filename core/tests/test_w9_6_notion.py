"""W9-6: Notion connector client, markdown conversion, and REST surface."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from atlas.api import notion_integration_router
from atlas.connectors import notion


class FakeResponse:
    def __init__(self, status: int, payload: dict) -> None:
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


CALLS: list[dict] = []


def fake_http(method: str, url: str, headers: dict, body: dict | None, params: dict | None):
    CALLS.append({"method": method, "url": url, "headers": headers, "body": body, "params": params})
    if url.endswith("/v1/search"):
        return FakeResponse(200, {"results": [{
            "object": "page", "id": "page-1", "url": "https://notion.so/page-1",
            "last_edited_time": "2026-01-01T00:00:00Z",
            "properties": {"title": {"type": "title", "title": [
                {"type": "text", "text": {"content": "Roadmap"}},
            ]}},
        }]})
    if url.endswith("/v1/pages/page-1"):
        return FakeResponse(200, {
            "id": "page-1", "url": "https://notion.so/page-1",
            "last_edited_time": "2026-01-01T00:00:00Z",
            "properties": {"title": {"type": "title", "title": [
                {"type": "text", "text": {"content": "Roadmap"}},
            ]}},
        })
    if url.endswith("/v1/blocks/page-1/children"):
        if method == "PATCH":
            return FakeResponse(200, {"results": body.get("children", [])})
        return FakeResponse(200, {"has_more": False, "results": [
            {"type": "heading_2", "heading_2": {"rich_text": [
                {"type": "text", "plain_text": "Goals"},
            ]}},
            {"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [
                {"type": "text", "plain_text": "ship W9"},
            ]}},
            {"type": "to_do", "to_do": {"checked": True, "rich_text": [
                {"type": "text", "plain_text": "tests"},
            ]}},
        ]})
    if url.endswith("/v1/pages"):
        return FakeResponse(200, {"id": "page-2", "url": "https://notion.so/page-2"})
    return FakeResponse(404, {"message": "not found"})


@pytest.mark.unit
async def test_client_search_read_append_create_never_leaks_token() -> None:
    CALLS.clear()
    client = notion.NotionClient("notion-secret-token", http=fake_http)
    found = await client.search("road", page_size=5)
    assert found["count"] == 1 and found["results"][0]["title"] == "Roadmap"
    assert CALLS[0]["headers"]["Authorization"] == "Bearer notion-secret-token"
    assert CALLS[0]["headers"]["Notion-Version"] == notion.NOTION_VERSION
    page = await client.read_page("page-1")
    assert page["title"] == "Roadmap"
    assert "## Goals" in page["markdown"]
    assert "- ship W9" in page["markdown"]
    appended = await client.append_markdown("page-1", "## Plan\n- one\n- two")
    assert appended["appended"] >= 1
    created = await client.create_page("page-1", "New page", "# Heading")
    assert created["id"] == "page-2"
    assert "notion-secret-token" not in str(found) + str(page) + str(created)


@pytest.mark.unit
async def test_client_maps_http_auth_error_without_echoing_token() -> None:
    def unauthorized(_method, _url, _headers, _body, _params):
        return FakeResponse(401, {"message": "unauthorized"})

    client = notion.NotionClient("notion-secret-token", http=unauthorized)
    with pytest.raises(notion.NotionAPIError) as excinfo:
        await client.search("x")
    assert excinfo.value.status_code == 502
    assert "notion-secret-token" not in excinfo.value.detail


@pytest.mark.unit
def test_markdown_conversion_round_trip() -> None:
    blocks = notion.markdown_to_blocks(
        "# Title\n\nparagraph\n\n- bullet\n- [x] done\n\n1. first\n\n> quote\n\n```py\nx = 1\n```"
    )
    kinds = [block["type"] for block in blocks]
    assert kinds == [
        "heading_1", "paragraph", "bulleted_list_item", "to_do",
        "numbered_list_item", "quote", "code",
    ]
    assert notion.block_to_markdown(blocks[0]) == "# Title"
    assert notion.block_to_markdown(blocks[3]) == "- [x] done"
    assert notion.block_to_markdown({"type": "divider", "divider": {}}) == "---"


@pytest.mark.unit
async def test_notion_router_status_and_search_use_fake_client(monkeypatch) -> None:
    monkeypatch.setattr(
        notion_integration_router, "_client",
        lambda: notion.NotionClient("token", http=fake_http),
    )
    result = await notion_integration_router.notion_search(
        notion_integration_router.NotionSearchPayload(query="road"),
    )
    assert result["count"] == 1
    monkeypatch.setattr(
        notion, "credential_status",
        lambda: {"configured": True, "key_hint": "…oken", "secret_name": notion.NOTION_SECRET_NAME},
    )
    status = await notion_integration_router.notion_status()
    assert status["configured"] is True
    assert "token" not in status["key_hint"].removeprefix("…")


@pytest.mark.unit
async def test_notion_router_maps_missing_credential_to_503(monkeypatch) -> None:
    def missing():
        raise notion.NotionAPIError(503, "Notion 尚未配置。")

    monkeypatch.setattr(notion_integration_router, "_client", missing)
    with pytest.raises(HTTPException) as excinfo:
        await notion_integration_router.notion_read_page("page-1")
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "notion_error"