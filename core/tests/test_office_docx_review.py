from __future__ import annotations

import zipfile

import docx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.office_router import router
from atlas.office import docx_review

pytestmark = pytest.mark.unit


def _make_docx(path, paragraphs=("第一段：季度营收增长。", "第二段：需要补充数据来源。")):
    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    document.save(str(path))
    return path


def test_add_and_list_comments_by_quote_and_paragraph(tmp_path):
    path = _make_docx(tmp_path / "report.docx")

    added = docx_review.review_docx(
        str(path), "add", quote="季度营收", text="请补充数据来源", author="审阅者",
    )
    assert added["status"] == "ok"
    assert added["comment"]["id"] == 1

    second = docx_review.review_docx(str(path), "add", paragraph=2, text="这句需要改写")
    assert second["status"] == "ok"
    assert second["comment"]["id"] == 2

    listed = docx_review.list_comments(str(path))
    assert [row["text"] for row in listed["comments"]] == ["请补充数据来源", "这句需要改写"]
    assert listed["comments"][0]["author"] == "审阅者"

    with zipfile.ZipFile(path) as archive:
        assert "word/comments.xml" in archive.namelist()
        document_xml = archive.read("word/document.xml").decode("utf-8")
        content_types = archive.read("[Content_Types].xml").decode("utf-8")
        rels = archive.read("word/_rels/document.xml.rels").decode("utf-8")
    assert "commentRangeStart" in document_xml
    assert "commentReference" in document_xml
    assert "comments+xml" in content_types
    assert "comments.xml" in rels


def test_comment_requires_unique_anchor(tmp_path):
    path = _make_docx(tmp_path / "dupes.docx", ("重复文本 A", "重复文本 B"))

    result = docx_review.review_docx(str(path), "add", quote="重复文本", text="check")

    assert result["status"] == "error"
    assert result["code"] == "invalid_request"
    assert "paragraph=N" in result["message"]


def test_tracked_insert_list_and_accept(tmp_path):
    path = _make_docx(tmp_path / "insert.docx")

    inserted = docx_review.review_docx(
        str(path), "insert", paragraph=1, text="（新增说明）", author="Atlas",
    )
    assert inserted["status"] == "ok"
    assert inserted["revision"]["kind"] == "insert"

    listed = docx_review.list_revisions(str(path))
    assert listed["insertions"] == 1
    assert listed["revisions"][0]["text"] == "（新增说明）"
    assert docx_review.review_docx(str(path), "list_revisions")["count"] == 1
    # Pending insertions live inside w:ins, so plain paragraph text still excludes them.
    assert "（新增说明）" not in docx.Document(str(path)).paragraphs[0].text

    accepted = docx_review.review_docx(str(path), "accept")
    assert accepted["status"] == "ok"
    assert accepted["resolved"] == 1
    assert docx_review.list_revisions(str(path))["count"] == 0
    assert "（新增说明）" in docx.Document(str(path)).paragraphs[0].text


def test_tracked_delete_and_reject_restore_text(tmp_path):
    path = _make_docx(tmp_path / "delete.docx")

    deleted = docx_review.review_docx(str(path), "delete", paragraph=1, author="Atlas")
    assert deleted["status"] == "ok"
    assert deleted["revision"]["kind"] == "delete"
    # The deleted text is marked as w:delText, not visible body text any more.
    assert "第一段：季度营收增长。" not in docx.Document(str(path)).paragraphs[0].text

    rejected = docx_review.review_docx(str(path), "reject")
    assert rejected["status"] == "ok"
    assert rejected["resolved"] == 1
    restored = docx.Document(str(path)).paragraphs[0].text
    assert "第一段：季度营收增长。" in restored
    assert docx_review.list_revisions(str(path))["count"] == 0


def test_out_path_keeps_source_and_workspace_boundary(tmp_path):
    path = _make_docx(tmp_path / "source.docx")
    output = tmp_path / "reviewed.docx"

    result = docx_review.review_docx(
        str(path), "insert", paragraph=1, text="outside", out_path=str(output),
    )

    assert result["status"] == "ok"
    assert output.is_file()
    assert docx_review.list_revisions(str(path))["count"] == 0
    escape = docx_review.review_docx(
        str(path), "insert", paragraph=1, text="x", root=str(tmp_path), out_path="../escape.docx",
    )
    assert escape["status"] == "error"
    assert escape["code"] == "invalid_path"


def test_review_routes(tmp_path):
    path = _make_docx(tmp_path / "api.docx")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    added = client.post("/api/office/docx/comments", json={
        "root": str(tmp_path), "path": "api.docx", "action": "add",
        "quote": "季度营收", "text": "API 批注",
    })
    assert added.status_code == 200
    assert added.json()["comment"]["text"] == "API 批注"

    comments = client.post("/api/office/docx/comments", json={
        "root": str(tmp_path), "path": "api.docx", "action": "list",
    })
    assert comments.status_code == 200
    assert comments.json()["count"] == 1

    inserted = client.post("/api/office/docx/revisions", json={
        "root": str(tmp_path), "path": "api.docx", "action": "insert",
        "paragraph": 2, "text": "API 修订",
    })
    assert inserted.status_code == 200
    revisions = client.post("/api/office/docx/revisions", json={
        "root": str(tmp_path), "path": "api.docx", "action": "list",
    })
    assert revisions.status_code == 200
    assert revisions.json()["insertions"] == 1

    missing = client.post("/api/office/docx/comments", json={
        "root": str(tmp_path), "path": "missing.docx", "action": "list",
    })
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "input_missing"