"""PAR-10 T6-6: registry plan + version facts through the real plugin HTTP entries.

Both entries are exercised against temporary loopback registries that speak
real HTTP. Package-manager processes are local Node scripts (the task forbids
real npm/pnpm network traffic): they log the registry URL they receive and,
for successful attempts, really fetch the packument/tarball over loopback.

The loopback registry is authorised the same way production code authorises a
fallback: it is listed in ``fallbackRegistries`` (or, for the "public primary"
scenarios, the test points the configured public primary at loopback). No
account, credential, or real registry is used.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import plugins_router
from atlas.api.app_services import AppServices
from atlas.plugins import registry_install
from atlas.plugins.registry_install import build_install_plan
from atlas.plugins.runtime import PluginRuntime

pytestmark = pytest.mark.unit

OFFICIAL_PUBLIC = "https://registry.npmjs.org/"
MIRROR = "https://registry.npmmirror.com/"
SECRET = "par10-t6-6-secret"
TOKEN = "par10-t6-6-token"

_DEMO_PACKUMENT = {
    "name": "demo-pkg",
    "dist-tags": {"latest": "2.0.0"},
    "versions": {
        "0.9.0": {"name": "demo-pkg", "version": "0.9.0"},
        "1.0.0": {"name": "demo-pkg", "version": "1.0.0"},
        "1.1.0-beta.1": {"name": "demo-pkg", "version": "1.1.0-beta.1"},
        "1.1.0": {
            "name": "demo-pkg", "version": "1.1.0",
            "peerDependencies": {"atlas": "^1"},
        },
        "2.0.0": {
            "name": "demo-pkg", "version": "2.0.0",
            "peerDependencies": {"atlas": ">=2 <3"},
            "deprecated": "use 2.1",
            "dsh": {"bundle": {"entry": "index.js"}},
        },
    },
}


def _fixture_packument(base_url: str) -> dict[str, Any]:
    def version(number: str, **extra: Any) -> dict[str, Any]:
        manifest = {
            "name": "fixture-plugin",
            "version": number,
            "dependencies": {"fixture-dependency": "1.0.0"},
            "dist": {"tarball": f"{base_url}fixture-plugin/-/fixture-plugin-{number}.tgz"},
        }
        manifest.update(extra)
        return manifest

    return {
        "name": "fixture-plugin",
        "dist-tags": {"latest": "2.0.0"},
        "versions": {
            "1.0.0": version("1.0.0"),
            "1.1.0-beta.1": version("1.1.0-beta.1"),
            "1.1.0": version("1.1.0"),
            "2.0.0": version("2.0.0"),
        },
    }


def _dependency_packument() -> dict[str, Any]:
    return {
        "name": "fixture-dependency",
        "dist-tags": {"latest": "1.0.0"},
        "versions": {"1.0.0": {"name": "fixture-dependency", "version": "1.0.0"}},
    }


def _package_archive() -> bytes:
    files = {
        "package/package.json": json.dumps({
            "name": "fixture-plugin",
            "version": "1.0.0",
            "dependencies": {"fixture-dependency": "1.0.0"},
        }),
        "package/plugin.json": json.dumps({"name": "fixture-plugin", "version": "1.0.0"}),
        "package/README.md": "fixture\n",
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class _RegistryHandler(BaseHTTPRequestHandler):
    """Serve the loopback packument surface for one ``_Registry`` mode."""

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        server = self.server
        server.requests.append({  # type: ignore[attr-defined]
            "path": self.path,
            "headers": {key: value for key, value in self.headers.items()},
        })
        route = server.routes.get(self.path)  # type: ignore[attr-defined]
        if route is None:
            self._send(404, b'{"error":"Not found"}')
            return
        route(self)

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _Registry:
    def __init__(self, mode: str, *, cross_url: str | None = None) -> None:
        self.mode = mode
        self.cross_url = cross_url
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _RegistryHandler)
        self._server.daemon_threads = True
        self._server.requests = self.requests  # type: ignore[attr-defined]
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}/"
        self._server.base_url = self.base_url  # type: ignore[attr-defined]
        self._server.routes = self._build_routes()  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _Registry:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _build_routes(self) -> dict[str, Any]:
        archive = _package_archive()

        def json_route(payload: dict[str, Any]):
            return lambda handler: handler._send(200, json.dumps(payload).encode("utf-8"))

        def bytes_route(payload: bytes):
            return lambda handler: handler._send(
                200, payload, {"Content-Type": "application/octet-stream"},
            )

        def redirect(location: str):
            return lambda handler: handler._send(302, b"", {"Location": location})

        routes: dict[str, Any] = {}
        if self.mode == "ok":
            routes["/demo-pkg"] = json_route(_DEMO_PACKUMENT)
            routes["/@scope%2Fpkg"] = json_route(_DEMO_PACKUMENT)
            routes["/same-redirect"] = redirect("/demo-pkg")
            routes["/fixture-plugin"] = json_route(_fixture_packument(self.base_url))
            routes["/fixture-dependency"] = json_route(_dependency_packument())
            for number in ("1.0.0", "1.1.0-beta.1", "1.1.0", "2.0.0"):
                routes[f"/fixture-plugin/-/fixture-plugin-{number}.tgz"] = bytes_route(archive)
        elif self.mode == "missing":
            routes["/missing-pkg"] = lambda handler: handler._send(404, b'{"error":"not found"}')
        elif self.mode == "error":
            routes["/demo-pkg"] = lambda handler: handler._send(500, b'{"error":"boom"}')
            routes["/fixture-plugin"] = lambda handler: handler._send(500, b'{"error":"boom"}')
            routes["/fixture-dependency"] = lambda handler: handler._send(500, b'{"error":"boom"}')
        elif self.mode == "broken":
            routes["/demo-pkg"] = lambda handler: handler._send(200, b"{not json")
        elif self.mode == "huge":
            routes["/demo-pkg"] = lambda handler: handler._send(200, b"{" + b" " * 4096 + b"}")
        elif self.mode == "slow":
            def slow(handler: BaseHTTPRequestHandler) -> None:
                time.sleep(1.0)
                handler._send(200, json.dumps(_DEMO_PACKUMENT).encode("utf-8"))
            routes["/demo-pkg"] = slow
        elif self.mode == "cross-redirect":
            routes["/demo-pkg"] = redirect(self.cross_url or "http://127.0.0.1:1/other")
        return routes


def _write_fake_tool(
    path: Path, tool: str, archive: Path, log: Path, rules: dict[str, Any],
) -> None:
    config = {"tool": tool, "archive": str(archive), "log": str(log), "rules": rules}
    source = """
const fs = require('fs');
const http = require('http');
const path = require('path');
const cfg = __CONFIG__;
const args = process.argv.slice(2);
const flag = (name) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : '';
};
const registry = args.filter((value) => value.startsWith('--registry='))
  .map((value) => value.slice('--registry='.length))[0] || '';
const cwd = process.cwd();
fs.appendFileSync(cfg.log, JSON.stringify({tool: cfg.tool, registry, cwd}) + '\\n');
const rule = cfg.rules[registry] || cfg.rules[registry.replace(/\\/$/, '')] || cfg.rules['*'] || {};
const destination = flag('--pack-destination') || cwd;
const spec = (args[0] === 'pack' ? args[1] : '').replace(/^npm:/, '');
function get(url) {
  return new Promise((resolve, reject) => {
    const request = http.get(url, (response) => {
      const chunks = [];
      response.on('data', (chunk) => chunks.push(chunk));
      response.on('end', () => resolve({status: response.statusCode, body: Buffer.concat(chunks)}));
    });
    request.on('error', reject);
    request.setTimeout(10000, () => request.destroy(new Error('timeout')));
  });
}
(async () => {
  const extra = rule.echoDestination ? `workspace: ${destination}\\n` : '';
  if (rule.ok) {
    if (rule.fetch) {
      const target = cfg.tool === 'npm'
        ? registry + spec
        : registry + 'fixture-dependency';
      let response;
      try {
        response = await get(target);
      } catch (error) {
        process.stdout.write('npm ERR! code ENETUNREACH\\n' + extra);
        process.exit(1);
      }
      if (response.status !== 200) {
        process.stdout.write('npm ERR! code E404\\nnpm ERR! 404 Not Found\\n' + extra);
        process.exit(1);
      }
      if (cfg.tool === 'npm') {
        const packument = JSON.parse(response.body.toString('utf8'));
        const latest = packument['dist-tags'].latest;
        const tarball = packument.versions[latest].dist.tarball;
        const archive = await get(tarball);
        if (archive.status !== 200) {
          process.stdout.write('npm ERR! code E404\\n' + extra);
          process.exit(1);
        }
        fs.writeFileSync(path.join(destination, `fixture-plugin-${latest}.tgz`), archive.body);
      }
    } else if (cfg.tool === 'npm') {
      fs.copyFileSync(cfg.archive, path.join(destination, 'fixture-plugin-1.0.0.tgz'));
    }
    process.stdout.write((rule.output || 'ok\\n') + extra);
    process.exit(0);
  }
  process.stdout.write((rule.output || '') + extra);
  process.exit(rule.code || 1);
})();
""".replace("__CONFIG__", json.dumps(config))
    path.write_text(source, encoding="utf-8")


def _calls(log: Path) -> list[dict[str, Any]]:
    if not log.is_file():
        return []
    lines = log.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _registries(result: dict[str, Any], key: str) -> list[Any]:
    return [item.get("registry") for item in result.get("final", {}).get(key, [])]


@pytest.fixture()
def tools(tmp_path: Path) -> dict[str, Path]:
    log = tmp_path / "calls.jsonl"
    npm_entry = tmp_path / "fake-npm.cjs"
    pnpm_entry = tmp_path / "fake-pnpm.cjs"
    archive = tmp_path / "fixture-plugin-1.0.0.tgz"
    archive.write_bytes(_package_archive())
    _write_fake_tool(npm_entry, "npm", archive, log, {})
    _write_fake_tool(pnpm_entry, "pnpm", archive, log, {})
    return {"npm": npm_entry, "pnpm": pnpm_entry, "log": log}


def _set_tools(monkeypatch: pytest.MonkeyPatch, tools: dict[str, Path]) -> None:
    monkeypatch.setenv("ATLAS_NPM_ENTRY", str(tools["npm"]))
    monkeypatch.setenv("ATLAS_PNPM_ENTRY", str(tools["pnpm"]))


def _unit_archive(tools: dict[str, Path]) -> Path:
    return Path(tools["npm"]).with_name("fixture-plugin-1.0.0.tgz")


def _rewrite_tools(
    tools: dict[str, Path], npm_rules: dict[str, Any], pnpm_rules: dict[str, Any],
) -> None:
    archive = _unit_archive(tools)
    _write_fake_tool(tools["npm"], "npm", archive, tools["log"], npm_rules)
    _write_fake_tool(tools["pnpm"], "pnpm", archive, tools["log"], pnpm_rules)


def _make_runtime(tmp_path: Path, name: str) -> PluginRuntime:
    return PluginRuntime([tmp_path / f"{name}-installed"], tmp_path / f"{name}-state.json")  # noqa: PLR2004


def _app(runtime: PluginRuntime) -> FastAPI:
    app = FastAPI()
    app.state.services = AppServices(plugin_runtime=runtime)
    app.include_router(plugins_router.router)
    return app


async def _reload_extensions() -> dict[str, Any]:
    return {"loaded": []}


def _client(runtime: PluginRuntime, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(
        plugins_router, "_server", lambda: type("Server", (), {
            "_reload_extensions": staticmethod(_reload_extensions),
            "_refresh_extension_sources": staticmethod(lambda: None),
        })(),
    )
    return TestClient(_app(runtime))


def _version_client() -> TestClient:
    """The version route needs no plugin runtime; mount the router alone."""
    app = FastAPI()
    app.include_router(plugins_router.router)
    return TestClient(app)


def _post_install(
    client: TestClient, payload: dict[str, Any], request_id: str,
) -> tuple[Any, dict[str, Any]]:
    started = client.post("/api/plugins/install", json={**payload, "requestId": request_id})
    final = client.get(f"/api/plugins/install/{request_id}?wait_ms=10000").json()
    return started, final


def _install_until_completed(
    client: TestClient, payload: dict[str, Any], request_id: str, *, attempts: int = 4,
) -> tuple[Any, dict[str, Any], str]:
    """Install through the HTTP entry, retrying the known Windows rename flake.

    ``_copy_replace`` occasionally hits ``PermissionError`` while another
    process still holds a staging file (the same flake documented for the
    existing install-operation suite). The registry attempts already passed at
    that point; retrying with a fresh requestId is a harness accommodation, not
    a product retry, and the returned id is the one callers must reuse.
    """
    started: Any = None
    final: dict[str, Any] = {}
    used = request_id
    for index in range(attempts):
        used = request_id if index == 0 else f"{request_id}-retry{index}"
        started, final = _post_install(client, payload, used)
        if final.get("status") == "completed":
            return started, final, used
        if final.get("failureType") != "PermissionError":
            return started, final, used
        time.sleep(0.2)
    return started, final, used


def _close(runtime: PluginRuntime) -> None:
    asyncio.run(runtime.close_install_operations())


# ---------------------------------------------------------------------------
# Install entry: public-source fallback, private isolation, spec host
# ---------------------------------------------------------------------------


def test_install_entry_falls_back_from_public_primary_over_real_http(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    with _Registry("ok") as public, _Registry("ok") as mirror:
        # The configured public primary is a loopback registry for this test;
        # the request still has to authorise the fallback explicitly.
        monkeypatch.setattr(registry_install, "OFFICIAL_NPM_REGISTRY", public.base_url)
        npm_rules = {
            public.base_url: {"ok": False, "code": 1, "output": "npm ERR! code ENOTFOUND\n"},
            mirror.base_url: {"ok": True, "fetch": True, "output": "added 1 package\n"},
        }
        pnpm_rules = {
            public.base_url: {
                "ok": False, "code": 1,
                "output": "ERR_PNPM_META_FETCH_FAIL: network error\n",
            },
            mirror.base_url: {"ok": True, "fetch": True, "output": "Packages: +1\nDone\n"},
        }
        _rewrite_tools(tools, npm_rules, pnpm_rules)
        runtime = _make_runtime(tmp_path, "install-fallback")
        with _client(runtime, monkeypatch) as client:
            started, final, _request_id = _install_until_completed(client, {
                "source": "npm:fixture-plugin",
                "sourceType": "npm",
                "registry": public.base_url,
                "fallbackRegistries": [mirror.base_url],
            }, "fallback-real-http")
        _close(runtime)

    plan = started.json()["registryPlan"]
    assert started.status_code == 200, started.text
    assert plan["registries"] == [public.base_url, mirror.base_url]
    assert final["status"] == "completed", json.dumps(final, ensure_ascii=False, default=str)
    assert final["result"]["name"] == "fixture-plugin"
    assert _registries({"final": final}, "registryAttempts") == [public.base_url, mirror.base_url]
    assert _registries({"final": final}, "dependencyAttempts") == [public.base_url, mirror.base_url]
    calls = [(call["tool"], call["registry"]) for call in _calls(tools["log"])]
    npm_calls = [call for call in calls if call[0] == "npm"]
    pnpm_calls = [call for call in calls if call[0] == "pnpm"]
    assert npm_calls[:2] == [("npm", public.base_url), ("npm", mirror.base_url)]
    assert pnpm_calls[:2] == [("pnpm", public.base_url), ("pnpm", mirror.base_url)]
    # Real HTTP really reached the fallback registry for packument + tarball
    # and for the dependency resolution.
    paths = [request["path"] for request in mirror.requests]
    assert "/fixture-plugin" in paths
    assert "/fixture-dependency" in paths
    assert any(path.endswith(".tgz") for path in paths)
    assert public.requests == []


def test_install_entry_private_registry_failure_does_not_fall_back(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    with _Registry("missing") as private, _Registry("ok") as public:
        _rewrite_tools(tools, {
            private.base_url: {"ok": True, "fetch": True},
            public.base_url: {"ok": True, "fetch": True},
        }, {
            private.base_url: {"ok": True},
            public.base_url: {"ok": True},
        })
        runtime = _make_runtime(tmp_path, "install-private")
        with _client(runtime, monkeypatch) as client:
            started, final = _post_install(client, {
                "source": "npm:missing-pkg",
                "sourceType": "npm",
                "registry": private.base_url,
                "fallbackRegistries": [public.base_url],
            }, "private-no-fallback")
        _close(runtime)

    plan = started.json()["registryPlan"]
    assert plan["registries"] == [private.base_url]
    assert plan["registryRefusal"] == "requested-registry-not-configured"
    assert final["status"] == "failed"
    assert final["failureAttribution"] == "registry"
    assert [request["path"] for request in private.requests] == ["/missing-pkg"]
    assert public.requests == []


def test_install_entry_spec_host_failure_does_not_fall_back(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    with _Registry("ok") as registry:
        _rewrite_tools(tools, {
            OFFICIAL_PUBLIC: {
                "ok": False, "code": 1,
                "output": "fatal: unable to access 'https://git.example.invalid/plugins/demo.tgz': "
                          "Could not resolve host: git.example.invalid\n",
            },
            registry.base_url: {"ok": True, "fetch": True},
        }, {registry.base_url: {"ok": True}})
        runtime = _make_runtime(tmp_path, "install-spec-host")
        with _client(runtime, monkeypatch) as client:
            started, final = _post_install(client, {
                "source": "https://git.example.invalid/plugins/demo.tgz",
                "sourceType": "npm",
                "registry": OFFICIAL_PUBLIC,
                "fallbackRegistries": [registry.base_url],
            }, "spec-host-no-fallback")
        _close(runtime)

    plan = started.json()["registryPlan"]
    assert plan["specKind"] == "tarball"
    assert plan["specHost"] == "git.example.invalid"
    assert final["status"] == "failed"
    assert final["failureAttribution"] == "spec-host"
    assert final["registryOutcome"]["fallbackRefused"] is True
    assert registry.requests == []


def test_install_entry_never_stores_registry_credentials(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _set_tools(monkeypatch, tools)
    registry_url = f"http://builder:{SECRET}@127.0.0.1:9/private/"
    normalized = "http://127.0.0.1:9/private/"
    _rewrite_tools(tools, {
        registry_url: {
            "ok": False, "code": 1, "echoDestination": True,
            "output": f"npm ERR! request to {registry_url} failed\n"
                      f"npm ERR! //127.0.0.1/:_authToken={TOKEN}\n"
                      "npm ERR! cache C:\\Users\\alice\\private\\npm-cache\n",
        },
    }, {})
    runtime = _make_runtime(tmp_path, "install-credentials")
    with _client(runtime, monkeypatch) as client:
        started, final = _post_install(client, {
            "source": "npm:fixture-plugin",
            "sourceType": "npm",
            "registry": registry_url,
        }, "credential-redaction")
    _close(runtime)

    body = json.dumps({"started": started.json(), "final": final}, ensure_ascii=False)
    assert started.json()["registryPlan"]["registries"] == [normalized]
    assert final["status"] == "failed"
    for secret in (SECRET, TOKEN, "alice", "builder"):
        assert secret not in body
        assert secret not in caplog.text
    assert "<redacted>" in json.dumps(final["registryAttempts"])
    # The raw URL *is* issued to the package manager (the fake tool log shows
    # it); it must never reach install state or the HTTP response.
    assert _calls(tools["log"])[0]["registry"] == registry_url


def test_install_entry_rejects_invalid_registry_and_fallback_shapes(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    runtime = _make_runtime(tmp_path, "install-invalid")
    with _client(runtime, monkeypatch) as client:
        invalid_registry = client.post("/api/plugins/install", json={
            "source": "npm:fixture-plugin", "sourceType": "npm",
            "registry": "ftp://example.invalid/",
        })
        missing_source = client.post("/api/plugins/install", json={"registry": OFFICIAL_PUBLIC})
        bad_fallbacks = client.post("/api/plugins/install", json={
            "source": "npm:fixture-plugin", "sourceType": "npm",
            "registry": OFFICIAL_PUBLIC, "fallbackRegistries": "not-a-list",
        })
        toolarge = client.post("/api/plugins/install", json={
            "source": "npm:fixture-plugin", "sourceType": "npm",
            "registry": OFFICIAL_PUBLIC,
            "fallbackRegistries": [f"https://mirror{i}.example.invalid/" for i in range(9)],
        })
    _close(runtime)

    assert invalid_registry.status_code == 400
    assert "ftp://" not in invalid_registry.text
    assert missing_source.status_code == 422
    assert bad_fallbacks.status_code == 422
    assert toolarge.status_code == 422


def test_install_request_id_idempotency_includes_authorised_fallbacks(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    with _Registry("ok") as registry:
        _rewrite_tools(tools, {
            registry.base_url: {"ok": True, "fetch": True, "output": "added 1 package\n"},
        }, {
            registry.base_url: {"ok": True, "fetch": True, "output": "Packages: +1\nDone\n"},
        })
        runtime = _make_runtime(tmp_path, "idempotent")
        payload = {
            "source": "npm:fixture-plugin", "sourceType": "npm",
            "registry": registry.base_url,
        }
        with _client(runtime, monkeypatch) as client:
            first, final, used = _install_until_completed(
                client, payload, "idempotent-request",
            )
            repeat = client.post("/api/plugins/install", json={
                **payload, "requestId": used,
            })
            conflict = client.post("/api/plugins/install", json={
                **payload, "requestId": used,
                "fallbackRegistries": [registry.base_url],
            })
        _close(runtime)

    assert first.status_code == 200
    assert final["status"] == "completed"
    assert repeat.status_code == 200
    assert repeat.json()["requestId"] == used
    assert conflict.status_code == 400
    assert "different install request" in conflict.json()["detail"]


# ---------------------------------------------------------------------------
# Version entry: fields, prerelease, fallback/isolation, redirect and bounds
# ---------------------------------------------------------------------------


def _versions(client: TestClient, **params: Any) -> Any:
    return client.get("/api/plugins/registry/versions", params=params)


def test_version_entry_returns_fields_and_prerelease_order() -> None:
    with _Registry("ok") as registry:
        client = _version_client()
        response = _versions(
            client, name="demo-pkg", registry=registry.base_url,
            installed="1.0.0", version="2.0.0",
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["registry"] == registry.base_url
    assert body["registryPlan"]["registries"] == [registry.base_url]
    assert body["registryPlan"]["decision"] == "requested-custom"
    # Same plan builder as the install entry, for identical registry inputs.
    install_plan, _ = build_install_plan("demo-pkg", registry=registry.base_url)
    assert body["registryPlan"] == install_plan.to_dict()
    assert body["registryAttempts"] == [{
        "registry": registry.base_url, "ok": True,
        "failureKind": None, "attribution": None,
    }]
    assert body["newer_versions"] == ["1.1.0-beta.1", "1.1.0", "2.0.0"]
    assert body["facts"] == {
        "peerDependencies": {"atlas": ">=2 <3"},
        "deprecated": "use 2.1",
        "dsh": {"bundle": {"entry": "index.js"}},
    }
    headers = registry.requests[0]["headers"]
    assert "Authorization" not in headers
    assert "Cookie" not in headers


def test_version_entry_defaults_to_latest() -> None:
    with _Registry("ok") as registry:
        client = _version_client()
        response = _versions(
            client, name="demo-pkg", registry=registry.base_url, installed="1.1.0",
        )
    assert response.status_code == 200, response.text
    assert response.json()["target_version"] == "2.0.0"
    assert response.json()["newer_versions"] == ["2.0.0"]


def test_version_entry_public_failure_falls_back_over_real_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _Registry("error") as public, _Registry("ok") as mirror:
        monkeypatch.setattr(registry_install, "OFFICIAL_NPM_REGISTRY", public.base_url)
        client = _version_client()
        response = _versions(
            client, name="demo-pkg", registry=public.base_url,
            installed="1.0.0", fallbackRegistries=[mirror.base_url],
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["registry"] == mirror.base_url
    assert body["registryPlan"]["registries"] == [public.base_url, mirror.base_url]
    install_plan, _ = build_install_plan(
        "demo-pkg", registry=public.base_url,
        fallback_registries=[mirror.base_url],
    )
    assert body["registryPlan"] == install_plan.to_dict()
    assert [attempt["ok"] for attempt in body["registryAttempts"]] == [False, True]
    assert [request["path"] for request in public.requests] == ["/demo-pkg"]
    assert [request["path"] for request in mirror.requests] == ["/demo-pkg"]


def test_version_entry_private_failure_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _Registry("error") as private, _Registry("ok") as public:
        client = _version_client()
        response = _versions(
            client, name="demo-pkg", registry=private.base_url,
            installed="1.0.0", fallbackRegistries=[public.base_url],
        )
    assert response.status_code == 502
    assert private.base_url not in response.text
    body = response.json()
    assert body["detail"] == "注册表读取失败"
    # The plan the version entry used is the same plan an install request gets.
    plan, _ = build_install_plan(
        "demo-pkg", registry=private.base_url, fallback_registries=[public.base_url],
    )
    assert plan.to_dict()["registries"] == [private.base_url]
    assert plan.to_dict()["registryRefusal"] == "requested-registry-not-configured"
    assert public.requests == []


def test_version_entry_redirect_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    with _Registry("ok") as target:
        with _Registry("cross-redirect", cross_url=target.base_url + "demo-pkg") as source:
            client = _version_client()
            crossed = _versions(
                client, name="demo-pkg", registry=source.base_url, installed="1.0.0",
            )
        with _Registry("ok") as same_origin:
            client = _version_client()
            followed = _versions(
                client, name="same-redirect", registry=same_origin.base_url, installed="1.0.0",
            )
    assert crossed.status_code == 502
    assert target.requests == []
    assert followed.status_code == 200, followed.text
    assert [request["path"] for request in same_origin.requests] == [
        "/same-redirect", "/demo-pkg",
    ]


def test_version_entry_timeout_and_size_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    with _Registry("slow") as slow:
        monkeypatch.setattr(plugins_router, "_REGISTRY_TIMEOUT_SECONDS", 0.25)
        client = _version_client()
        started = time.monotonic()
        timed_out = _versions(
            client, name="demo-pkg", registry=slow.base_url, installed="1.0.0",
        )
        elapsed = time.monotonic() - started
    assert timed_out.status_code == 502
    assert elapsed < 3.0

    with _Registry("huge") as huge:
        monkeypatch.setattr(plugins_router, "_REGISTRY_MAX_BYTES", 1024)
        client = _version_client()
        oversized = _versions(
            client, name="demo-pkg", registry=huge.base_url, installed="1.0.0",
        )
    assert oversized.status_code == 502


def test_version_entry_rejects_unknown_and_credential_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _Registry("ok") as registry:
        client = _version_client()
        bad_scheme = _versions(
            client, name="demo-pkg", registry="ftp://example.invalid/", installed="1.0.0",
        )
        credentials = _versions(
            client, name="demo-pkg",
            registry=f"http://user:{SECRET}@127.0.0.1:9/", installed="1.0.0",
        )
        bad_fallback = _versions(
            client, name="demo-pkg", registry=registry.base_url,
            installed="1.0.0",
            fallbackRegistries=[f"http://user:{SECRET}@127.0.0.1:9/"],
        )
        missing = client.get("/api/plugins/registry/versions", params={
            "name": "demo-pkg", "installed": "1.0.0",
        })
    assert bad_scheme.status_code == 400
    assert credentials.status_code == 400
    assert bad_fallback.status_code == 400
    assert missing.status_code == 422
    for response in (bad_scheme, credentials, bad_fallback):
        assert SECRET not in response.text


def test_version_entry_broken_packument_and_missing_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        _Registry("broken") as broken,
        _Registry("missing") as missing,
        _Registry("ok") as present,
    ):
        client = _version_client()
        broken_response = _versions(
            client, name="demo-pkg", registry=broken.base_url, installed="1.0.0",
        )
        missing_response = _versions(
            client, name="missing-pkg", registry=missing.base_url, installed="1.0.0",
        )
        missing_version = _versions(
            client, name="demo-pkg", registry=present.base_url,
            installed="1.0.0", version="9.9.9",
        )
    assert broken_response.status_code == 502
    assert missing_response.status_code == 404
    assert missing_version.status_code == 404


# ---------------------------------------------------------------------------
# Successful install + existing plugin lifecycle through the HTTP surface
# ---------------------------------------------------------------------------


def test_successful_install_then_listing_and_uninstall(
    tmp_path: Path, tools: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tools(monkeypatch, tools)
    with _Registry("ok") as registry:
        _rewrite_tools(tools, {
            registry.base_url: {"ok": True, "fetch": True, "output": "added 1 package\n"},
        }, {
            registry.base_url: {"ok": True, "fetch": True, "output": "Packages: +1\nDone\n"},
        })
        runtime = _make_runtime(tmp_path, "lifecycle")
        with _client(runtime, monkeypatch) as client:
            started, final, _request_id = _install_until_completed(client, {
                "source": "npm:fixture-plugin",
                "sourceType": "npm",
                "registry": registry.base_url,
            }, "lifecycle-install")
            listed = client.get("/api/plugins").json()
            removed = client.delete("/api/plugins/fixture-plugin")
            after = client.get("/api/plugins").json()
        _close(runtime)

    assert started.status_code == 200, started.text
    assert final["status"] == "completed", json.dumps(final, ensure_ascii=False, default=str)
    assert [plugin["name"] for plugin in listed["plugins"]] == ["fixture-plugin"]
    assert listed["plugins"][0]["installed"] is True
    assert removed.status_code == 200
    assert removed.json()["removed"] is True
    assert after["plugins"] == []
