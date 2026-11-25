"""HPACK-44 Skills Hub discovery tests: real local HTTP sources, dedupe, cache, traversal."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from atlas.skills.hub import (
    DirectorySource,
    GitHubSource,
    HubError,
    HubSearchEngine,
    HubSourceError,
    LocalIndexSource,
    StaticIndexSource,
)

pytestmark = pytest.mark.unit

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url: str) -> tuple[int, bytes]:
    try:
        with _OPENER.open(url, timeout=10) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


class _ServerState:
    def __init__(self) -> None:
        self.routes: dict[str, object] = {}
        self.requests: list[str] = []
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        path = urlsplit(self.path).path
        state = self.server.state  # type: ignore[attr-defined]
        with state.lock:
            state.requests.append(self.path)
        route = state.routes.get(path)
        if route is None:
            status, body = 404, b"not found"
        elif isinstance(route, tuple):
            status, body = route
        else:
            status, body = 200, route
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


@pytest.fixture()
def http_server():
    state = _ServerState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state, base
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _json(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _index(items: list[dict]) -> bytes:
    return _json({"skills": items})


def _entry(
    skill_id: str,
    name: str,
    *,
    description: str = "A demo skill used by the hub discovery tests.",
    version: str = "1.0.0",
    path: str = "",
    digest: str = "rev-1",
    tags: list[str] | None = None,
) -> dict:
    return {
        "id": skill_id,
        "name": name,
        "description": description,
        "version": version,
        "tags": tags or [],
        "path": path,
        "digest": digest,
    }


async def test_parallel_search_dedupes_by_canonical_name_and_ranks(
    http_server,
) -> None:
    state, base = http_server
    state.routes["/official/index.json"] = _index([
        _entry("official/helper", "helper", path="skills/helper.json", digest="rev-o"),
        _entry(
            "official/helper-pro", "helper-pro", path="skills/helper-pro.json",
            description="An extended helper skill.", digest="rev-op",
        ),
    ])
    state.routes["/community/index.json"] = _index([
        _entry("community/helper", "helper", path="skills/helper.json", digest="rev-c"),
        _entry(
            "community/demo-helper", "demo-helper", path="skills/demo.json",
            description="A community demo helper.", digest="rev-d",
        ),
    ])
    engine = HubSearchEngine([
        StaticIndexSource("official", f"{base}/official/index.json", http_get=_http_get),
        StaticIndexSource("community", f"{base}/community/index.json", http_get=_http_get),
    ])
    result = await engine.search("helper", limit=20)
    assert result.errors == ()
    assert result.sources_queried == ("official", "community")
    assert [item.name for item in result.items] == ["helper", "helper-pro", "demo-helper"]
    winner = result.items[0]
    assert winner.source == "official"
    assert winner.trust_level == "official"
    alternates = winner.raw["alternates"]
    assert [alternate["id"] for alternate in alternates] == ["community/helper"]
    assert alternates[0]["source"] == "community"


async def test_one_failing_source_only_lands_in_errors(http_server) -> None:
    state, base = http_server
    state.routes["/official/index.json"] = (500, b"boom")
    state.routes["/community/index.json"] = _index([
        _entry("community/solo", "solo-skill", path="skills/solo.json"),
    ])
    engine = HubSearchEngine([
        StaticIndexSource("official", f"{base}/official/index.json", http_get=_http_get),
        StaticIndexSource("community", f"{base}/community/index.json", http_get=_http_get),
    ])
    result = await engine.search("solo")
    assert [item.name for item in result.items] == ["solo-skill"]
    assert result.errors[0]["source"] == "official"
    assert "500" in result.errors[0]["error"]
    assert result.sources_queried == ("official", "community")
    with pytest.raises(HubError):
        await engine.search("solo", source="missing-source")


async def test_cache_hit_avoids_http_and_ttl_expiry_refetches(http_server) -> None:
    state, base = http_server
    state.routes["/cache/index.json"] = _index([
        _entry("cache/one", "cache-skill", path="skills/one.json"),
    ])
    now = [0.0]
    engine = HubSearchEngine(
        [StaticIndexSource("cache", f"{base}/cache/index.json", http_get=_http_get)],
        cache_ttl=0.5,
        clock=lambda: now[0],
    )
    first = await engine.search("cache")
    assert len(state.requests) == 1
    second = await engine.search("cache")
    assert len(state.requests) == 1
    assert second.items == first.items
    now[0] = 0.4
    await engine.search("cache")
    assert len(state.requests) == 1
    now[0] = 1.0
    await engine.search("cache")
    assert len(state.requests) == 2
    engine.invalidate()
    await engine.search("cache")
    assert len(state.requests) == 3


async def test_unsafe_ids_and_index_paths_are_rejected(http_server) -> None:
    state, base = http_server
    state.routes["/safe/index.json"] = _index([])
    source = StaticIndexSource("safe", f"{base}/safe/index.json", http_get=_http_get)
    for skill_id in ("", "../etc/passwd", "/absolute", "a/../../b", "file:///etc/passwd"):
        with pytest.raises(HubSourceError):
            await source.fetch(skill_id)
    state.routes["/bad/index.json"] = _index([
        _entry("bad/one", "bad-skill", path="../escape.json"),
    ])
    bad_source = StaticIndexSource("bad", f"{base}/bad/index.json", http_get=_http_get)
    with pytest.raises(HubSourceError):
        await bad_source.search("bad")


async def test_directory_source_reads_real_subdirectories(tmp_path: Path) -> None:
    root = tmp_path / "local"
    skill_dir = root / "alpha-skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: alpha-skill\n"
        "version: 2.0.0\n"
        "description: A local directory skill used by discovery tests.\n"
        "---\n"
        "# alpha-skill\n\nLocal body text for the directory source.\n",
        encoding="utf-8",
        newline="",
    )
    (skill_dir / "scripts" / "run.py").write_text("print('a')\n", encoding="utf-8")
    source = DirectorySource("local", root)
    results = await source.search("alpha")
    assert len(results) == 1
    assert results[0].name == "alpha-skill"
    assert results[0].version == "2.0.0"
    bundle = await source.fetch("alpha-skill")
    assert set(bundle.files) == {"SKILL.md", "scripts/run.py"}
    assert len(await source.revisions("alpha-skill")) == 64
    with pytest.raises(HubSourceError):
        await source.fetch("../alpha-skill")


async def test_local_index_source_inline_and_file_bundles(tmp_path: Path) -> None:
    root = tmp_path / "catalog"
    root.mkdir()
    bundle = {
        "files": {
            "SKILL.md": (
                "---\nname: file-skill\nversion: 1.0.0\n"
                "description: A file-backed local index skill for tests.\n---\n"
                "# file-skill\n\nBody text for the file-backed local skill.\n"
            ),
            "notes.md": "# notes\n",
        },
    }
    (root / "file-skill.json").write_text(json.dumps(bundle), encoding="utf-8")
    index = {
        "skills": [
            {
                "id": "local/file-skill", "name": "file-skill",
                "description": "A file-backed local index skill for tests.",
                "version": "1.0.0", "path": "file-skill.json", "digest": "loc-1",
            },
            {
                "id": "local/inline-skill", "name": "inline-skill",
                "description": "An inline local index skill for tests.",
                "version": "1.1.0", "digest": "loc-2",
                "files": {
                    "SKILL.md": (
                        "---\nname: inline-skill\nversion: 1.1.0\n"
                        "description: An inline local index skill for tests.\n---\n"
                        "# inline-skill\n\nInline body text for the local skill.\n"
                    ),
                },
            },
        ],
    }
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    source = LocalIndexSource("local", root / "index.json")
    results = await source.search("skill")
    assert {item.name for item in results} == {"file-skill", "inline-skill"}
    file_bundle = await source.fetch("local/file-skill")
    assert set(file_bundle.files) == {"SKILL.md", "notes.md"}
    inline_bundle = await source.fetch("local/inline-skill")
    assert set(inline_bundle.files) == {"SKILL.md"}
    assert await source.revisions("local/file-skill") == "loc-1"
    with pytest.raises(HubSourceError):
        await source.fetch("../index.json")


async def test_github_source_uses_tree_and_raw_urls(http_server) -> None:
    state, base = http_server
    skill_md = (
        "---\nname: github-skill\nversion: 3.0.0\n"
        "description: A GitHub-shaped skill served by the fake API.\n---\n"
        "# github-skill\n\nGitHub body text for the source test.\n"
    )
    state.routes["/repos/acme/skills/git/trees/main"] = _json({
        "sha": "tree-sha-1",
        "tree": [
            {"path": "demo/SKILL.md", "type": "blob", "mode": "100644"},
            {"path": "demo/notes.md", "type": "blob", "mode": "100644"},
            {"path": "demo", "type": "tree", "mode": "040000"},
        ],
    })
    state.routes["/raw/acme/skills/main/demo/SKILL.md"] = skill_md.encode("utf-8")
    state.routes["/raw/acme/skills/main/demo/notes.md"] = b"# notes\n"
    source = GitHubSource(
        "github", api_base=base, http_get=_http_get, owner="acme", repo="skills",
    )
    results = await source.search("github")
    assert len(results) == 1
    assert results[0].id == "acme/skills/demo"
    assert results[0].name == "github-skill"
    assert results[0].description == "A GitHub-shaped skill served by the fake API."
    bundle = await source.fetch("acme/skills/demo")
    assert set(bundle.files) == {"SKILL.md", "notes.md"}
    assert await source.revisions("acme/skills/demo") == "tree-sha-1"


async def test_github_source_falls_back_to_contents_api(http_server) -> None:
    state, base = http_server
    skill_md = (
        "---\nname: fallback-skill\nversion: 4.0.0\n"
        "description: A GitHub contents-API fallback skill for tests.\n---\n"
        "# fallback-skill\n\nContents API body text for the fallback test.\n"
    )
    state.routes["/repos/acme/fallback/git/trees/main"] = _json({
        "sha": "tree-fallback",
        "tree": [
            {"path": "demo/SKILL.md", "type": "blob", "mode": "100644"},
            {"path": "demo/notes.md", "type": "blob", "mode": "100644"},
        ],
    })
    state.routes["/repos/acme/fallback/contents/demo/SKILL.md"] = _json({
        "encoding": "base64",
        "content": base64.b64encode(skill_md.encode("utf-8")).decode("ascii"),
    })
    state.routes["/repos/acme/fallback/contents/demo/notes.md"] = _json({
        "encoding": "base64",
        "content": base64.b64encode(b"# notes\n").decode("ascii"),
    })
    source = GitHubSource(
        "github", api_base=base, http_get=_http_get, owner="acme", repo="fallback",
    )
    results = await source.search("fallback")
    assert [item.name for item in results] == ["fallback-skill"]
    bundle = await source.fetch("acme/fallback/demo")
    assert set(bundle.files) == {"SKILL.md", "notes.md"}
    assert bundle.files["notes.md"] == "# notes\n"


async def test_github_source_rejects_symlink_members(http_server) -> None:
    state, base = http_server
    state.routes["/repos/acme/bad/git/trees/main"] = _json({
        "sha": "tree-bad",
        "tree": [
            {"path": "demo/SKILL.md", "type": "blob", "mode": "100644"},
            {"path": "demo/evil", "type": "blob", "mode": "120000"},
        ],
    })
    state.routes["/raw/acme/bad/main/demo/SKILL.md"] = (
        b"---\nname: bad-skill\nversion: 1.0.0\n"
        b"description: A skill whose bundle contains a symlink entry.\n---\n"
        b"# bad-skill\n\nBody text for the symlink rejection test.\n"
    )
    source = GitHubSource(
        "github", api_base=base, http_get=_http_get, owner="acme", repo="bad",
    )
    with pytest.raises(HubSourceError):
        await source.fetch("acme/bad/demo")


def test_search_engine_unknown_source_raises() -> None:
    engine = HubSearchEngine([])
    with pytest.raises(HubError):
        asyncio.run(engine.search("anything", source="nope"))
