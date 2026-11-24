"""F09 version facts: newer published versions and the fields that gate updates.

The pure functions are tested directly; the optional read-only registry route
(``GET /api/plugins/registry/versions``) is tested against a loopback fake
registry only, never the real npm registry. The route ships as a pending wiring
patch while ``plugins_router.py``/``plugins/runtime.py`` are in flight, so the
HTTP tests skip when the route is not registered.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.plugins_router import router as plugins_router
from atlas.plugins.version_facts import (
    is_prerelease,
    is_valid_version,
    newer_versions,
    select_version,
    version_facts,
)

pytestmark = pytest.mark.unit

VERSION_ROUTE = "/api/plugins/registry/versions"
_HAS_VERSION_ROUTE = any(
    getattr(route, "path", None) == VERSION_ROUTE for route in plugins_router.routes
)
requires_route = pytest.mark.skipif(
    not _HAS_VERSION_ROUTE,
    reason="version route is a pending wiring patch (plugins_router.py in flight)",
)


# ---------------------------------------------------------------------------
# newer_versions
# ---------------------------------------------------------------------------


def test_newer_versions_returns_strictly_newer_ascending() -> None:
    available = ["1.10.0", "0.9.0", "1.2.0", "1.0.0", "1.1.0", "0.9.9"]
    assert newer_versions("1.0.0", available) == ["1.1.0", "1.2.0", "1.10.0"]


def test_newer_versions_orders_prereleases_by_semver_precedence() -> None:
    available = [
        "2.0.0", "1.0.1", "1.0.1-alpha.10", "1.0.1-alpha.2",
        "1.0.0", "2.0.0-beta", "2.0.0-alpha",
    ]
    assert newer_versions("1.0.0", available) == [
        "1.0.1-alpha.2",
        "1.0.1-alpha.10",
        "1.0.1",
        "2.0.0-alpha",
        "2.0.0-beta",
        "2.0.0",
    ]


def test_newer_versions_current_is_latest_returns_empty() -> None:
    assert newer_versions("2.0.0", ["1.0.0", "1.5.0", "2.0.0"]) == []


def test_newer_versions_accepts_a_single_string_version() -> None:
    # pnpm prints a package with one version as a string, not a one-item array.
    assert newer_versions("1.0.0", "1.1.0") == ["1.1.0"]
    assert newer_versions("1.1.0", "1.1.0") == []


def test_newer_versions_accepts_a_dsh_style_answer_object() -> None:
    answer = {"versions": ["1.1.0", "0.9.0", "1.2.0"], "time": {}, "dist-tags": {}}
    assert newer_versions("1.0.0", answer) == ["1.1.0", "1.2.0"]
    single = {"versions": "1.3.0", "time": {}, "dist-tags": {}}
    assert newer_versions("1.0.0", single) == ["1.3.0"]


def test_newer_versions_skips_invalid_available_entries() -> None:
    available: list[Any] = ["1.1.0", "not-a-version", None, "1.2", 3, "1.2.0"]
    assert newer_versions("1.0.0", available) == ["1.1.0", "1.2.0"]


@pytest.mark.parametrize("current", ["not-a-version", "", "1.0", "01.2.3", None, 1.2, True])
def test_newer_versions_rejects_an_invalid_current(current: Any) -> None:
    with pytest.raises(ValueError):
        newer_versions(current, ["1.0.0"])


@pytest.mark.parametrize("available", [None, 42, object()])
def test_newer_versions_rejects_non_iterable_available(available: Any) -> None:
    with pytest.raises(ValueError):
        newer_versions("1.0.0", available)


def test_newer_versions_can_exclude_prereleases() -> None:
    available = ["1.1.0-beta.1", "1.1.0", "1.2.0-rc.1"]
    assert newer_versions("1.0.0", available, include_prerelease=False) == ["1.1.0"]


def test_newer_versions_ignores_build_metadata_and_accepts_v_prefix() -> None:
    available = ["=1.0.0+abc", "1.0.0", "1.0.1+build"]
    # Build metadata never affects precedence: 1.0.0+build == 1.0.0.
    assert newer_versions("v1.0.0", available) == ["1.0.1+build"]


def test_is_valid_version_and_is_prerelease() -> None:
    assert is_valid_version("1.2.3")
    assert is_valid_version("v1.2.3")
    assert not is_valid_version("1.2")
    assert not is_valid_version(None)
    assert is_prerelease("1.0.0-beta.1")
    assert not is_prerelease("1.0.0")
    with pytest.raises(ValueError):
        is_prerelease("nope")


# ---------------------------------------------------------------------------
# version_facts
# ---------------------------------------------------------------------------


def _packument() -> dict[str, Any]:
    return {
        "name": "demo-pkg",
        "dist-tags": {"latest": "2.0.0", "beta": "3.0.0-beta.1"},
        "versions": {
            "1.0.0": {
                "name": "demo-pkg",
                "version": "1.0.0",
                "peerDependencies": {"atlas": "^1.0.0"},
            },
            "2.0.0": {
                "name": "demo-pkg",
                "version": "2.0.0",
                "engines": {"node": ">=18"},
                "peerDependencies": {"atlas": ">=2 <3", "optional-pe": None},
                "deprecated": "use 3.x",
                "dsh": {"bundle": {"platforms": ["win32"], "entry": "index.js"}},
            },
            "3.0.0-beta.1": {
                "name": "demo-pkg",
                "version": "3.0.0-beta.1",
                "peerDependencies": {"atlas": ">=3"},
            },
        },
    }


def test_version_facts_reads_the_latest_dist_tag() -> None:
    metadata = _packument()
    assert select_version(metadata) == "2.0.0"
    assert version_facts(metadata) == {
        "peerDependencies": {"atlas": ">=2 <3"},
        "deprecated": "use 3.x",
        "dsh": {"bundle": {"platforms": ["win32"], "entry": "index.js"}},
    }


def test_version_facts_reads_an_explicit_packument_version() -> None:
    assert version_facts(_packument(), version="1.0.0") == {
        "peerDependencies": {"atlas": "^1.0.0"},
        "deprecated": False,
        "dsh": {},
    }
    assert select_version(_packument(), version="1.0.0") == "1.0.0"


def test_version_facts_falls_back_to_highest_stable_without_dist_tags() -> None:
    metadata = {
        "versions": {
            "1.0.0": {"version": "1.0.0"},
            "2.0.0-beta.4": {"version": "2.0.0-beta.4"},
            "2.1.0-beta.1": {"version": "2.1.0-beta.1"},
        },
    }
    assert select_version(metadata) == "1.0.0"
    prereleases_only = {
        "versions": {
            "2.0.0-beta.4": {"version": "2.0.0-beta.4"},
            "2.1.0-beta.1": {"version": "2.1.0-beta.1"},
        },
    }
    assert select_version(prereleases_only) == "2.1.0-beta.1"


def test_version_facts_normalizes_missing_peer_dependencies() -> None:
    assert version_facts({"version": "1.0.0"})["peerDependencies"] == {}
    assert version_facts({"peerDependencies": None})["peerDependencies"] == {}
    assert version_facts({"peerDependencies": ["atlas"]})["peerDependencies"] == {}


def test_version_facts_drops_non_string_peer_dependency_values() -> None:
    facts = version_facts({
        "peerDependencies": {"atlas": "^2", "broken": None, "number": 3},
    })
    assert facts["peerDependencies"] == {"atlas": "^2"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("use v2", "use v2"),
        ("", False),
        ("   ", False),
        (True, True),
        (False, False),
        (None, False),
        (1, False),
    ],
)
def test_version_facts_normalizes_deprecated(raw: Any, expected: Any) -> None:
    assert version_facts({"version": "1.0.0", "deprecated": raw})["deprecated"] == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"bundle": {"entry": "index.js"}}, {"bundle": {"entry": "index.js"}}),
        ({}, {}),
        (None, {}),
        ("yes", {}),
        (["bundle"], {}),
        (True, {}),
    ],
)
def test_version_facts_normalizes_dsh(raw: Any, expected: Any) -> None:
    assert version_facts({"version": "1.0.0", "dsh": raw})["dsh"] == expected


def test_version_facts_accepts_a_bare_version_manifest() -> None:
    manifest = {
        "name": "demo-pkg",
        "version": "4.5.6",
        "peerDependencies": {"atlas": ">=4"},
        "deprecated": "old",
        "dsh": {"bundle": {}},
    }
    assert select_version(manifest) == "4.5.6"
    assert version_facts(manifest) == {
        "peerDependencies": {"atlas": ">=4"},
        "deprecated": "old",
        "dsh": {"bundle": {}},
    }


def test_version_facts_returns_only_the_declared_fields() -> None:
    metadata = _packument()
    # Registry manifests also carry unrelated and sensitive-looking fields;
    # the fact extraction must not echo them.
    selected = metadata["versions"]["2.0.0"]
    selected["_authToken"] = "should-not-leak"
    selected["scripts"] = {"postinstall": "evil"}
    selected["dist"] = {"tarball": "https://example.invalid/demo.tgz"}
    facts = version_facts(metadata)
    assert set(facts) == {"peerDependencies", "deprecated", "dsh"}
    serialized = json.dumps(facts)
    assert "_authToken" not in serialized
    assert "should-not-leak" not in serialized
    assert "scripts" not in serialized
    assert "dist" not in serialized


@pytest.mark.parametrize("metadata", [None, [], "text", 7, True])
def test_version_facts_rejects_non_object_metadata(metadata: Any) -> None:
    with pytest.raises(ValueError):
        version_facts(metadata)


def test_version_facts_rejects_malformed_packuments() -> None:
    with pytest.raises(ValueError):
        version_facts({"versions": []})
    with pytest.raises(ValueError):
        version_facts({"versions": {"1.0.0": "not-a-manifest"}})
    with pytest.raises(ValueError):
        version_facts({"versions": {}})
    with pytest.raises(ValueError):
        version_facts(_packument(), version="9.9.9")


def test_version_facts_does_not_mutate_the_input() -> None:
    metadata = _packument()
    before = json.dumps(metadata, sort_keys=True)
    facts = version_facts(metadata)
    facts["peerDependencies"]["atlas"] = "tampered"
    facts["dsh"]["bundle"] = "tampered"
    assert json.dumps(metadata, sort_keys=True) == before


# ---------------------------------------------------------------------------
# GET /api/plugins/registry/versions (pending wiring patch)
# ---------------------------------------------------------------------------

_DEMO_PACKUMENT = {
    "name": "demo-pkg",
    "dist-tags": {"latest": "2.0.0"},
    "versions": {
        "0.9.0": {"name": "demo-pkg", "version": "0.9.0"},
        "1.0.0": {"name": "demo-pkg", "version": "1.0.0"},
        "1.1.0-beta.1": {"name": "demo-pkg", "version": "1.1.0-beta.1"},
        "1.1.0": {
            "name": "demo-pkg",
            "version": "1.1.0",
            "peerDependencies": {"atlas": "^1"},
        },
        "2.0.0": {
            "name": "demo-pkg",
            "version": "2.0.0",
            "peerDependencies": {"atlas": ">=2 <3"},
            "deprecated": "use 2.1",
            "dsh": {"bundle": {"entry": "index.js"}},
        },
    },
}


class _FakeRegistryHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        if self.path in {"/demo-pkg", "/@scope%2Fpkg"}:
            self._answer(200, json.dumps(_DEMO_PACKUMENT).encode("utf-8"))
        elif self.path == "/missing":
            self._answer(404, b'{"error":"Not found"}')
        elif self.path == "/broken":
            self._answer(200, b"{not json")
        elif self.path == "/error":
            self._answer(500, b'{"error":"boom"}')
        else:
            self._answer(404, b'{"error":"Not found"}')

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.fixture
def registry_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRegistryHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(plugins_router)
    return TestClient(app)


@requires_route
def test_registry_versions_route_returns_newer_versions_and_facts(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={
            "name": "demo-pkg",
            "registry": registry_url,
            "installed": "1.0.0",
            "version": "2.0.0",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "demo-pkg"
    assert body["registry"] == registry_url
    assert body["installed"] == "1.0.0"
    assert body["target_version"] == "2.0.0"
    assert body["newer_versions"] == ["1.1.0-beta.1", "1.1.0", "2.0.0"]
    assert body["facts"] == {
        "peerDependencies": {"atlas": ">=2 <3"},
        "deprecated": "use 2.1",
        "dsh": {"bundle": {"entry": "index.js"}},
    }


@requires_route
def test_registry_versions_route_defaults_to_latest(registry_url: str) -> None:
    body = _client().get(
        VERSION_ROUTE,
        params={"name": "demo-pkg", "registry": registry_url, "installed": "1.1.0"},
    ).json()
    assert body["target_version"] == "2.0.0"
    assert body["newer_versions"] == ["2.0.0"]


@requires_route
def test_registry_versions_route_missing_package_is_404(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "missing", "registry": registry_url, "installed": "1.0.0"},
    )
    assert response.status_code == 404
    response = _client().get(
        VERSION_ROUTE,
        params={
            "name": "demo-pkg", "registry": registry_url,
            "installed": "1.0.0", "version": "9.9.9",
        },
    )
    assert response.status_code == 404


@requires_route
def test_registry_versions_route_encodes_scoped_package_names(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "@scope/pkg", "registry": registry_url, "installed": "1.0.0"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "@scope/pkg"


@requires_route
def test_registry_versions_route_rejects_bad_registry_urls(registry_url: str) -> None:
    for registry in (
        "ftp://example.com/",
        f"http://user:pass@{registry_url[7:]}",
        "http://127.0.0.1:notaport/",
    ):
        response = _client().get(
            VERSION_ROUTE,
            params={"name": "demo-pkg", "registry": registry, "installed": "1.0.0"},
        )
        assert response.status_code == 400, (registry, response.text)


@requires_route
def test_registry_versions_route_rejects_invalid_semver(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "demo-pkg", "registry": registry_url, "installed": "latest"},
    )
    assert response.status_code == 422
    response = _client().get(
        VERSION_ROUTE,
        params={
            "name": "demo-pkg", "registry": registry_url,
            "installed": "1.1.0", "version": "not-a-version",
        },
    )
    assert response.status_code == 422


@requires_route
def test_registry_versions_route_broken_packument_is_502(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "broken", "registry": registry_url, "installed": "1.0.0"},
    )
    assert response.status_code == 502
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "error", "registry": registry_url, "installed": "1.0.0"},
    )
    assert response.status_code == 502


@requires_route
def test_registry_versions_route_rejects_unsafe_package_name(registry_url: str) -> None:
    response = _client().get(
        VERSION_ROUTE,
        params={"name": "../demo", "registry": registry_url, "installed": "1.0.0"},
    )
    assert response.status_code == 400
