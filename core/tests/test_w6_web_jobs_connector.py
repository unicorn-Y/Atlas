"""Wave 6 slice W6-5: web hardening, jobs engine, connector closing contract.

Every test is offline: HTTP is a fake transport, DNS is an injected resolver,
processes are fake objects, and credential writes go to ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from atlas.connectors.archive import (
    MANIFEST_VERSION,
    CapabilityExport,
    ManifestError,
    SkillExport,
    build_upstream_manifest,
    dumps_manifest,
    loads_manifest,
    manifest_digest,
    validate_upstream_manifest,
)
from atlas.connectors.service import ConnectorError, ConnectorService
from atlas.connectors.tools import (
    build_connector_tool_handlers,
    connector_tool_definitions,
    connector_tool_registrations,
)
from atlas.jobs.engine import (
    JobEngine,
    JobResult,
    JobState,
)
from atlas.jobs.tools import (
    build_job_engine_tool_handlers,
    job_engine_tool_definitions,
    job_engine_tool_registrations,
)
from atlas.models.credential_store import LocalCredentialStore
from atlas.tools.web import WebRuntime
from atlas.tools.web_extract import (
    WebFetchNetworkError,
    WebFetchPolicyError,
    WebFetchTimeoutError,
    WebFetchTooLargeError,
    WebFetchUpstreamError,
    WebFetchValidationError,
    classify_fetch_error,
    classify_fetch_error_message,
    extract_html_title,
    extract_web,
    normalize_url,
    validate_fetch_url,
)

PUBLIC_IP = "93.184.216.34"


def _client_factory(transport: httpx.AsyncBaseTransport):
    def factory(**options: Any) -> httpx.AsyncClient:
        options.pop("allow_local", None)
        return httpx.AsyncClient(transport=transport, **options)
    return factory


def _resolver(mapping: dict[str, list[str]]):
    def resolve(host: str, _port: int) -> list[str]:
        if host not in mapping:
            raise OSError(f"no fake DNS record for {host}")
        return mapping[host]
    return resolve


class _RaiseTransport(httpx.AsyncBaseTransport):
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise self.exc


# --- web: URL normalization + SSRF -------------------------------------------


@pytest.mark.unit
def test_url_normalization_canonicalises_scheme_host_port_path_fragment() -> None:
    assert normalize_url("HTTPS://Example.COM:443") == "https://example.com/"
    assert normalize_url("http://Example.COM:80/a/../b?Q=1#frag") == "http://example.com/a/../b?Q=1"
    assert normalize_url("https://example.com:8443/x") == "https://example.com:8443/x"
    assert normalize_url("https://example.com/?") == "https://example.com/"
    with pytest.raises(WebFetchValidationError):
        normalize_url("ftp://example.com/file")
    with pytest.raises(WebFetchValidationError):
        normalize_url("https://user:pass@example.com/")


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://10.1.2.3/",
    "http://172.16.9.9/",
    "http://192.168.1.10/",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/",
    "http://[fe80::1]/",
    "http://[fc00::1]/",
    "http://0.0.0.0/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://service.internal/",
])
def test_ssrf_blocks_every_private_loopback_linklocal_and_metadata_class(url: str) -> None:
    with pytest.raises(WebFetchPolicyError) as caught:
        validate_fetch_url(url)
    assert caught.value.category == "blocked"


@pytest.mark.unit
def test_ssrf_blocks_hostnames_that_resolve_private_with_fake_dns() -> None:
    resolver = _resolver({"internal.example": ["10.0.0.5"]})
    with pytest.raises(WebFetchPolicyError):
        validate_fetch_url("https://internal.example/health", resolver=resolver)
    resolver = _resolver({"mixed.example": [PUBLIC_IP, "192.168.0.2"]})
    with pytest.raises(WebFetchPolicyError):
        validate_fetch_url("https://mixed.example/", resolver=resolver)
    resolver = _resolver({"public.example": [PUBLIC_IP]})
    assert validate_fetch_url("https://public.example/page", resolver=resolver) == (
        "https://public.example/page"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_allowed_public_host_fetches_with_fake_dns_and_transport() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            text=(
                "<html><head><title>Public Page</title></head><body>"
                "<nav>navigation noise</nav><h1>Heading</h1>"
                "<p>Body <a href=\"/detail\">detail</a> text.</p>"
                "</body></html>"
            ),
        )

    result = await extract_web(
        "https://public.example/page",
        resolver=_resolver({"public.example": [PUBLIC_IP]}),
        client_factory=_client_factory(httpx.MockTransport(respond)),
    )
    assert seen == ["https://public.example/page"]
    assert result["title"] == "Public Page"
    assert "Body" in str(result["text"])
    assert "navigation noise" not in str(result["text"])
    assert str(result["markdown"]).startswith("# Heading")
    assert "[detail](https://public.example/detail)" in str(result["markdown"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_redirect_to_private_is_blocked_and_never_requested() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    with pytest.raises(WebFetchPolicyError) as caught:
        await extract_web(
            "https://public.example/start",
            resolver=_resolver({"public.example": [PUBLIC_IP]}),
            client_factory=_client_factory(httpx.MockTransport(respond)),
        )
    assert caught.value.category == "blocked"
    assert seen == ["https://public.example/start"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_response_size_cap_and_text_title_extraction() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=b"x" * 4096))
    with pytest.raises(WebFetchTooLargeError) as caught:
        await extract_web(
            "https://public.example/big",
            resolver=_resolver({"public.example": [PUBLIC_IP]}),
            client_factory=_client_factory(transport),
            max_bytes=1024,
        )
    assert caught.value.category == "too_large"

    html = (
        "<html><head><meta property='og:title' content='OG Title'></head>"
        "<body><h1>Fallback H1</h1><p>Alpha <b>Beta</b>.</p></body></html>"
    )
    assert extract_html_title(html) == "OG Title"
    assert extract_html_title("<h1>Only H1</h1>") == "Only H1"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_timeout_and_network_errors_are_classified() -> None:
    resolver = _resolver({"public.example": [PUBLIC_IP]})
    with pytest.raises(WebFetchTimeoutError) as caught:
        await extract_web(
            "https://public.example/slow", resolver=resolver,
            client_factory=_client_factory(_RaiseTransport(httpx.ReadTimeout("timed out"))),
        )
    assert caught.value.category == "timeout"

    with pytest.raises(WebFetchNetworkError) as caught:
        await extract_web(
            "https://public.example/down", resolver=resolver,
            client_factory=_client_factory(_RaiseTransport(httpx.ConnectError("refused"))),
        )
    assert caught.value.category == "network"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upstream_4xx_5xx_and_validation_are_classified() -> None:
    resolver = _resolver({"public.example": [PUBLIC_IP]})
    for status in (404, 503):
        with pytest.raises(WebFetchUpstreamError) as caught:
            await extract_web(
                "https://public.example/missing", resolver=resolver,
                client_factory=_client_factory(
                    httpx.MockTransport(lambda _request, s=status: httpx.Response(s)),
                ),
            )
        assert caught.value.category == "upstream"
        assert caught.value.status_code == status
    with pytest.raises(WebFetchValidationError):
        await extract_web("ftp://public.example/file")


@pytest.mark.unit
def test_error_taxonomy_classifies_exceptions_and_surviving_messages() -> None:
    assert classify_fetch_error(WebFetchTimeoutError("x")) == "timeout"
    assert classify_fetch_error(WebFetchTooLargeError("x")) == "too_large"
    assert classify_fetch_error(httpx.ConnectError("x")) == "network"
    assert classify_fetch_error(httpx.HTTPStatusError(
        "x", request=httpx.Request("GET", "https://x"), response=httpx.Response(500),
    )) == "upstream"
    cases = {
        "HTTP 503: upstream down": "upstream",
        "网页内容超过 1024 字节，已停止读取。": "too_large",
        "跨源网页跳转已拒绝。": "blocked",
        "无法解析这个网址。": "validation",
        "read timed out": "timeout",
        "connection reset by peer": "network",
    }
    for message, category in cases.items():
        assert classify_fetch_error_message(message) == category


# --- web: runtime payloads ---------------------------------------------------


class _PageService:
    def __init__(self, page: dict[str, Any]) -> None:
        self.page = page
        self.urls: list[str] = []

    async def extract(
        self, urls: list[str], *, char_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self.urls.append(urls[0])
        return [{"url": urls[0], **self.page}]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_web_runtime_fetch_propagates_structured_error_categories() -> None:
    runtime = WebRuntime(_PageService({"error": "HTTP 503: overloaded"}))  # type: ignore[arg-type]
    result = await runtime.call_tool("web_fetch", {"url": "HTTPS://Example.COM:443"})
    assert result["is_error"] is True
    assert result["data"]["error_category"] == "upstream"

    runtime = WebRuntime(_PageService({  # type: ignore[arg-type]
        "error": "网页内容超过 500 字节，已停止读取。", "error_category": "too_large",
    }))
    result = await runtime.call_tool("web_fetch", {"url": "https://example.com/big"})
    assert result["data"]["error_category"] == "too_large"

    runtime = WebRuntime(_PageService({  # type: ignore[arg-type]
        "error": "出于安全考虑，不能读取内网或本机地址。", "error_category": "policy",
    }))
    result = await runtime.call_tool("web_fetch", {"url": "https://example.com/"})
    assert result["data"]["error_category"] == "policy"

    result = await WebRuntime(_PageService({})).call_tool(
        "web_fetch", {"url": "ftp://example.com/x"},  # type: ignore[arg-type]
    )
    assert result["data"]["error_category"] == "validation"


class _SearchService:
    async def search(self, query: str, limit: int, *, allowed_domains: Any,
                     blocked_domains: Any) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "served_by": "fixture",
                "web": [
                    {"title": "A", "url": "HTTPS://Example.COM", "description": "d",
                     "published": "2026-01-02", "site": "example.com"},
                    {"title": "bad", "url": "not-a-url", "description": "drop"},
                ],
            },
        }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_web_search_returns_structured_normalized_rows() -> None:
    data = await WebRuntime(_SearchService()).web_search("query")  # type: ignore[arg-type]
    assert data["provider"] == "fixture"
    assert data["result_count"] == 1
    row = data["results"][0]
    assert row["rank"] == 1
    assert row["url"] == "https://example.com/"
    assert row["domain"] == "example.com"
    assert row["published"] == "2026-01-02"
    assert row["provider"] == "fixture"


@pytest.mark.unit
def test_web_tool_registry_helpers_register_nothing_at_import() -> None:
    from atlas.tools.web import web_tool_definitions, web_tool_registrations

    definitions = web_tool_definitions()
    assert {item["name"] for item in definitions} == {"web_search", "web_fetch"}
    registrations = web_tool_registrations()
    assert {item["name"] for item in registrations} == {"web_search", "web_fetch"}
    assert all(item["is_async"] is True and item["toolset"] == "web" for item in registrations)


# --- jobs --------------------------------------------------------------------


class _FakeStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _size: int = 8192) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


class _FakeProcess:
    _next_pid = 4100

    def __init__(self, *, stdout: list[bytes] | None = None,
                 stderr: list[bytes] | None = None) -> None:
        type(self)._next_pid += 1
        self.pid = type(self)._next_pid
        self.returncode: int | None = None
        self.stdout = _FakeStream(stdout or [])
        self.stderr = _FakeStream(stderr or [])
        self._done = asyncio.Event()
        self._exit = 0

    async def wait(self) -> int:
        await self._done.wait()
        return self._exit

    def finish(self, code: int = 0) -> None:
        self._exit = code
        self.returncode = code
        self._done.set()


async def _wait_for(engine: JobEngine, job_id: str, predicate, timeout: float = 2.0):
    async def poll():
        while True:
            view = engine.get(job_id)
            if view is not None and predicate(view):
                return view
            await asyncio.sleep(0.005)
    return await asyncio.wait_for(poll(), timeout=timeout)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_state_machine_output_capture_and_ledger(tmp_path) -> None:
    root = tmp_path / "jobs"
    engine = await JobEngine(root, output_limit_bytes=32).start()
    gate = asyncio.Event()
    entered: list[str] = []

    async def runner(context) -> JobResult:
        entered.append(context.job_id)
        context.write_stdout("hello\n")
        context.write_stderr("warn\n")
        await gate.wait()
        return JobResult(exit_code=0)

    view = await engine.submit("report", label="demo", runner=runner)
    assert view.state == JobState.QUEUED
    await _wait_for(
        engine, view.id,
        lambda item: item.state == JobState.RUNNING and entered == [view.id],
    )
    assert entered == [view.id]
    gate.set()
    final = await engine.wait(view.id)
    assert final.state == JobState.SUCCEEDED
    assert final.exit_code == 0

    output = engine.output(view.id)
    assert output.stdout == "hello\n"
    assert output.stderr == "warn\n"
    assert output.stdout_bytes == 6

    ledger = json.loads((root / "jobs.json").read_text(encoding="utf-8"))
    assert ledger["version"] == 1
    record = next(item for item in ledger["jobs"] if item["id"] == view.id)
    assert record["state"] == "succeeded"
    assert record["stdout"] == "hello\n"
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_failure_and_bounded_output(tmp_path) -> None:
    engine = await JobEngine(tmp_path / "jobs", output_limit_bytes=16).start()

    async def boom(_context) -> None:
        raise RuntimeError("runner exploded")

    failed = await engine.submit("boom", runner=boom)
    final = await engine.wait(failed.id)
    assert final.state == JobState.FAILED
    assert "RuntimeError: runner exploded" in (final.error or "")

    async def noisy(context) -> JobResult:
        context.write_stdout(b"x" * 100)
        context.write_stderr(b"y" * 10)
        return JobResult(exit_code=0)

    noisy_view = await engine.submit("noisy", runner=noisy)
    await engine.wait(noisy_view.id)
    output = engine.output(noisy_view.id)
    assert len(output.stdout.encode("utf-8")) == 16
    assert output.stdout_bytes == 100
    assert output.stdout_dropped_bytes == 84
    assert output.stderr == "y" * 10
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_concurrency_cap_keeps_extra_jobs_queued(tmp_path) -> None:
    engine = await JobEngine(tmp_path / "jobs", max_concurrency=1).start()
    gate = asyncio.Event()
    active = 0
    peak = 0

    async def runner(_context) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await gate.wait()
        active -= 1

    first = await engine.submit("first", runner=runner)
    second = await engine.submit("second", runner=runner)
    await _wait_for(engine, first.id, lambda item: item.state == JobState.RUNNING)
    assert engine.get(second.id).state == JobState.QUEUED
    gate.set()
    await engine.wait(first.id)
    await engine.wait(second.id)
    assert peak == 1
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_max_runtime_timeout_settles_failed(tmp_path) -> None:
    engine = await JobEngine(tmp_path / "jobs").start()

    async def slow(_context) -> None:
        await asyncio.sleep(1)

    view = await engine.submit("slow", runner=slow, max_runtime=0.05)
    final = await engine.wait(view.id)
    assert final.state == JobState.FAILED
    assert "max runtime" in (final.error or "")
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_cancel_subprocess_invokes_process_tree_kill(tmp_path) -> None:
    process = _FakeProcess()
    launches: list[tuple[str, ...]] = []
    kills: list[int] = []

    async def launcher(spec):
        launches.append(spec.argv)
        return process

    engine = await JobEngine(
        tmp_path / "jobs", launcher=launcher, kill_tree=lambda pid: kills.append(int(pid)),
    ).start()
    view = await engine.submit("sleep", command=["fake-sleep", "60"])
    await _wait_for(
        engine, view.id,
        lambda item: item.state == JobState.RUNNING and item.pid == process.pid,
    )
    assert launches == [("fake-sleep", "60")]
    assert await engine.cancel(view.id) is True
    assert engine.get(view.id).state == JobState.CANCELLED
    assert kills == [process.pid]
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_process_streams_exit_codes_and_cancel_async_runner(tmp_path) -> None:
    process = _FakeProcess(stdout=[b"out-1\n", b"out-2\n"], stderr=[b"err\n"])

    async def launcher(_spec):
        return process

    engine = await JobEngine(tmp_path / "jobs", launcher=launcher).start()
    view = await engine.submit("command", command=["fake", "task"])
    await _wait_for(engine, view.id, lambda item: item.pid == process.pid)
    process.finish(0)
    final = await engine.wait(view.id)
    assert final.state == JobState.SUCCEEDED
    output = engine.output(view.id)
    assert output.stdout == "out-1\nout-2\n"
    assert output.stderr == "err\n"

    gate = asyncio.Event()

    async def waiter(_context) -> None:
        await gate.wait()

    pending = await engine.submit("wait", runner=waiter)
    await _wait_for(engine, pending.id, lambda item: item.state == JobState.RUNNING)
    assert await engine.cancel(pending.id) is True
    assert engine.get(pending.id).state == JobState.CANCELLED
    await engine.shutdown()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_orphan_recovery_marks_previous_running_record_interrupted(tmp_path) -> None:
    root = tmp_path / "jobs"
    engine = await JobEngine(root).start()
    gate = asyncio.Event()

    async def blocked(_context) -> None:
        await gate.wait()

    view = await engine.submit("orphan", runner=blocked)
    await _wait_for(engine, view.id, lambda item: item.state == JobState.RUNNING)

    async def ledger_has_running() -> None:
        while True:
            payload = json.loads((root / "jobs.json").read_text(encoding="utf-8"))
            record = next(item for item in payload["jobs"] if item["id"] == view.id)
            if record["state"] == "running":
                return
            await asyncio.sleep(0.005)

    await asyncio.wait_for(ledger_has_running(), timeout=2.0)
    snapshot = (root / "jobs.json").read_text(encoding="utf-8")
    await engine.shutdown()

    recovered_root = tmp_path / "recovered"
    recovered_root.mkdir()
    (recovered_root / "jobs.json").write_text(snapshot, encoding="utf-8")
    recovered = await JobEngine(recovered_root).start()
    orphan = recovered.get(view.id)
    assert orphan is not None
    assert orphan.state == JobState.INTERRUPTED
    assert "interrupted" in (orphan.error or "")
    assert orphan.kind == "orphan"
    await recovered.shutdown()


@pytest.mark.unit
def test_job_tool_helpers_expose_registry_ready_definitions() -> None:
    definitions = job_engine_tool_definitions()
    assert {item["name"] for item in definitions} == {
        "job_engine_start", "job_engine_status", "job_engine_output",
        "job_engine_cancel", "job_engine_list",
    }
    assert all(item["parameters"]["type"] == "object" for item in definitions)
    assert build_job_engine_tool_handlers.__name__ == "build_job_engine_tool_handlers"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_job_tool_registrations_and_envelopes(tmp_path) -> None:
    engine = await JobEngine(tmp_path / "jobs").start()
    registrations = job_engine_tool_registrations(engine)
    assert {item["name"] for item in registrations} == {
        "job_engine_start", "job_engine_status", "job_engine_output",
        "job_engine_cancel", "job_engine_list",
    }
    assert all(item["is_async"] and item["toolset"] == "jobs-engine" for item in registrations)

    handlers = build_job_engine_tool_handlers(engine)

    async def runner(_context) -> None:
        return None

    view = await engine.submit("tool", runner=runner)
    await engine.wait(view.id)
    listed = await handlers["job_engine_list"]({})
    assert listed["_multimodal"] is True
    assert any(item["id"] == view.id for item in listed["data"]["jobs"])
    missing = await handlers["job_engine_status"]({"job_id": "missing"})
    assert missing["is_error"] is True
    await engine.shutdown()


# --- connectors --------------------------------------------------------------


def _connector_service(tmp_path) -> tuple[ConnectorService, LocalCredentialStore]:
    store = LocalCredentialStore(path=tmp_path / "credentials.yaml")
    store.load()
    return ConnectorService(store=store, clock=lambda: 1000.0), store


@pytest.mark.unit
def test_connector_bind_status_revoke_and_masked_credential(tmp_path) -> None:
    service, store = _connector_service(tmp_path)
    secret = "sk-super-secret-123456"
    account = service.bind(
        "github", "work", display_name="Work GitHub", secret=secret,
        metadata={"team": "platform"},
    )
    assert account.status == "connected"
    assert account.credential_configured is True
    assert account.credential_ref == "ATLAS_CONNECTOR_GITHUB_WORK"
    assert account.credential_masked and secret not in account.credential_masked
    assert secret not in json.dumps(account.to_dict())
    assert store.resolve(account.credential_ref).value == secret  # stored, not exposed

    record = store.read_record("connectors/github")
    assert record is not None and record.kind == "grant"
    assert secret not in json.dumps(record.payload)

    status = service.status("github")
    assert status.status == "connected"
    assert secret not in json.dumps(status.to_dict())
    assert service.check("github").connector_id == "github"

    missing = service.bind("gitlab", "team", credential_ref="MISSING_CONNECTOR_TOKEN")
    assert missing.status == "missing_credentials"
    assert missing.credential_configured is False
    assert [view.connector_id for view in service.list()] == ["github", "gitlab"]
    assert service.revoke("github") is True
    assert service.status("github").status == "unbound"
    assert store.resolve("ATLAS_CONNECTOR_GITHUB_WORK") is None
    assert service.revoke("github") is False
    assert service.revoke("gitlab") is True


@pytest.mark.unit
def test_connector_external_reference_is_not_unset_on_revoke(tmp_path) -> None:
    service, store = _connector_service(tmp_path)
    store.set_ref("EXTERNAL_GITHUB_TOKEN", "external-secret-token")
    account = service.bind("github", "work", credential_ref="EXTERNAL_GITHUB_TOKEN")
    assert account.status == "connected"
    assert account.credential_masked
    assert "external-secret-token" not in json.dumps(account.to_dict())
    assert service.revoke("github") is True
    assert store.resolve("EXTERNAL_GITHUB_TOKEN") is not None
    assert store.read_record("connectors/github") is None


@pytest.mark.unit
def test_connector_operations_do_not_log_plaintext(tmp_path, monkeypatch) -> None:
    import atlas.connectors.service as service_module

    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    class _Log:
        def info(self, event, **fields):
            calls.append(("info", (event,), fields))

        def warning(self, event, **fields):
            calls.append(("warning", (event,), fields))

    monkeypatch.setattr(service_module, "log", _Log())
    service, _store = _connector_service(tmp_path)
    secret = "token-that-must-never-be-logged-987654"
    service.bind("linear", "personal", secret=secret)
    service.status("linear")
    service.revoke("linear")
    rendered = repr(calls)
    assert secret not in rendered
    assert "connector.bound" in rendered and "connector.revoked" in rendered


@pytest.mark.unit
def test_connector_archive_manifest_is_versioned_serialisable_and_digested() -> None:
    capabilities = [
        CapabilityExport(name="issues.read", description="Read issues", risk="read"),
        CapabilityExport(
            name="issues.write", description="Write issues", risk="write",
            input_schema={"type": "object"}, tags=("write",),
        ),
    ]
    skills = [
        SkillExport(
            name="issue-triage", description="Triage", files=("SKILL.md", "triage.md"),
            capabilities=("issues.read",),
        ),
    ]
    manifest = build_upstream_manifest(
        "github", "1.2.0", skills=skills, capabilities=capabilities,
        exported_at="2026-11-21T00:00:00+00:00", metadata={"channel": "stable"},
    )
    assert manifest["schema"] == "atlas.connector.upstream-archive"
    assert manifest["schema_version"] == MANIFEST_VERSION
    assert len(manifest["digest_sha256"]) == 64
    assert manifest_digest(manifest) == manifest["digest_sha256"]
    assert json.loads(json.dumps(manifest)) == manifest

    parsed = validate_upstream_manifest(manifest)
    assert parsed.skills[0].name == "issue-triage"
    assert parsed.capabilities[1].risk == "write"

    text = dumps_manifest(manifest)
    assert loads_manifest(text).to_dict()["connector_id"] == "github"

    tampered = dict(manifest)
    tampered["connector_version"] = "9.9.9"
    with pytest.raises(ManifestError, match="digest"):
        validate_upstream_manifest(tampered)

    future = dict(manifest, schema_version=99)
    future["digest_sha256"] = manifest_digest(future)
    with pytest.raises(ManifestError, match="schema_version"):
        validate_upstream_manifest(future)

    undeclared = build_upstream_manifest(
        "github", "1.2.0",
        skills=[{"name": "triage", "capabilities": ["missing.capability"]}],
        capabilities=[],
    )
    with pytest.raises(ManifestError, match="undeclared"):
        validate_upstream_manifest(undeclared)


@pytest.mark.unit
def test_connector_service_builds_manifest_for_bound_account(tmp_path) -> None:
    service, _store = _connector_service(tmp_path)
    service.bind("github", "work", secret="sk-manifest-test-123456")
    manifest = service.build_manifest(
        "github", "2.0.0",
        skills=[{"name": "triage", "capabilities": ["issues.read"]}],
        capabilities=[{"name": "issues.read", "description": "Read issues"}],
    )
    assert manifest["account_id"] == "work"
    assert manifest_digest(manifest) == manifest["digest_sha256"]
    assert validate_upstream_manifest(manifest).connector_version == "2.0.0"
    with pytest.raises(ConnectorError):
        service.build_manifest("unknown", "1.0.0")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_connector_tool_helpers_mask_credentials(tmp_path) -> None:
    service, _store = _connector_service(tmp_path)
    definitions = connector_tool_definitions()
    assert {item["name"] for item in definitions} == {
        "connector_list", "connector_status", "connector_bind",
        "connector_revoke", "connector_manifest",
    }
    registrations = connector_tool_registrations(service)
    assert all(item["is_async"] and item["toolset"] == "connectors" for item in registrations)

    handlers = build_connector_tool_handlers(service)
    secret = "sk-tool-secret-abcdef123456"
    bound = await handlers["connector_bind"]({
        "connector_id": "github", "account_id": "work", "secret": secret,
    })
    assert bound["is_error"] is False
    assert secret not in bound["content"][0]["text"]
    listed = await handlers["connector_list"]({})
    assert listed["data"]["connectors"][0]["status"] == "connected"
    manifest = await handlers["connector_manifest"]({
        "connector_id": "github", "connector_version": "1.0.0",
        "skills": [{"name": "triage", "capabilities": ["issues.read"]}],
        "capabilities": [{"name": "issues.read"}],
    })
    assert manifest["is_error"] is False
    assert manifest["data"]["account_id"] == "work"
    assert secret not in manifest["content"][0]["text"]
    revoked = await handlers["connector_revoke"]({"connector_id": "github"})
    assert revoked["data"]["revoked"] is True
    missing = await handlers["connector_status"]({"connector_id": "github"})
    assert missing["data"]["status"] == "unbound"
