"""PACK-49: nested config redaction, local OTel spans, and diagnostics/secrets hardening.

What is proven here, and nothing more:

1. ``secrets_store.scrub`` carries the full dotted path through nested
   dict/list/tuple structures, hides self-identifying credential shapes
   (``Bearer``, ``sk-``, header/assignment forms), and still leaves legitimate
   token *counts* readable.
2. ``GET /api/config/main`` returns a masked view of a real nested
   ``atlas.toml`` and ``user-settings.json``; ``PUT`` restores every mask from
   disk (including masks embedded in a sentence and inside inline tables), so a
   save cannot destroy a credential or write a placeholder.
3. ``POST /api/secrets/{name}/reveal`` fails closed for a remote peer, a browser
   context without a token, and a wrong token — the previous gate accepted *any*
   non-empty token from a loopback client — while the documented success paths
   still return 200 and log a value-free audit line.
4. ``GET /api/diagnostics/config-sources`` projects configuration through the
   same redaction authority, so ``authorization``/``cookie``/``dsn``/``webhook``
   names and tokens embedded in ordinary values are no longer echoed.
5. The local span sinks (in-memory ring + opt-in JSONL) record turn/tool/
   model_call spans with scrubbed attributes and work with no endpoint, no
   collector, no SDK, and no network; the OTLP channel behaviour is unchanged.

Every test is unit-marked because ``pyproject.toml`` defaults to ``-m unit``.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config as config_module
from atlas import secrets_store, telemetry
from atlas.api import config_editor_router, diagnostics_router, secrets_router
from tests.conftest import API_TOKEN

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_local_sinks(monkeypatch: pytest.MonkeyPatch):
    """Keep the process-wide local ring and exporter switches out of other tests."""
    monkeypatch.setitem(telemetry._local_export, "jsonl", False)
    monkeypatch.setitem(telemetry._local_export, "path", None)
    monkeypatch.delenv("ATLAS_LOCAL_SPANS_JSONL", raising=False)
    monkeypatch.delenv("ATLAS_LOCAL_SPANS_PATH", raising=False)
    telemetry.configure_local_spans(memory_limit=256)
    telemetry.clear_local_spans()
    yield
    telemetry.configure_local_spans(memory_limit=256)
    telemetry.clear_local_spans()


def _client(app: FastAPI, host: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(host, 50000))


# ---------------------------------------------------------------------------
# 1. Redaction: structure, content rules, and the numeric exemption
# ---------------------------------------------------------------------------

def test_scrub_masks_credentials_by_full_dotted_path_through_containers() -> None:
    bocha = "bocha0123456789abcdef0123456789"
    account = "account0123456789abcdef"
    nested = "nested0123456789abcdef"
    raw = {
        "web": {"keys": {"bocha": bocha}},
        "accounts": [{"name": "x", "api_key": account}],
        "layers": [{"inner": {"password": [nested]}}],
        "tuple": ("plain", 8192, True, None),
        "max_output_tokens": 8192,
        "token_budget": "16384",
    }

    scrubbed = secrets_store.scrub(raw)
    dumped = json.dumps(scrubbed, ensure_ascii=False)

    assert bocha not in dumped
    assert account not in dumped
    assert nested not in dumped
    assert scrubbed["web"]["keys"]["bocha"] != bocha
    assert scrubbed["accounts"][0]["api_key"] != account
    assert scrubbed["layers"][0]["inner"]["password"][0] != nested
    # A token *count* is not a token; the exemption survives the recursion.
    assert scrubbed["max_output_tokens"] == 8192
    assert scrubbed["token_budget"] == "16384"
    assert isinstance(scrubbed["tuple"], list)
    assert scrubbed["tuple"][1:] == [8192, True, None]


def test_scrub_leaves_ordinary_prose_and_counts_alone() -> None:
    for text in (
        "max_output_tokens = 8192",
        "token_budget = 16384",
        "the token budget is 8192",
        "read 42 files from D:/Atlas and report the count",
        "connected on 127.0.0.1:4010",
    ):
        assert secrets_store.scrub(text) == text


@pytest.mark.parametrize("token", [
    "abcdef0123456789abcdef",
    "sk-live0123456789abcdefghij",
])
@pytest.mark.parametrize("template", [
    "Authorization: Bearer {}",
    "Bearer {}",
    "Authorization: {}",
    "X-Api-Key: {}",
    "api_key={}",
    "access_token={}",
    "secret: {}",
    "password={}",
    "token={}",
    "sk-{}",
])
def test_content_rules_mask_self_identifying_credentials(template: str, token: str) -> None:
    text = template.format(token)

    scrubbed = secrets_store.scrub_bare_tokens(text)

    assert token not in scrubbed
    # Idempotent: scrubbing an already-masked line must not grow or corrupt it.
    assert secrets_store.scrub_bare_tokens(scrubbed) == scrubbed


def test_content_rules_never_mangle_secret_handles() -> None:
    # A handle is already a redacted reference; rewriting its middle would leave
    # the user with a placeholder the store can no longer resolve.
    for text in (
        "{{secret:ATLAS_API_KEY}}",
        "use {{secret:MY_LONG_SECRET_NAME}} here",
        "{{secret:SHORT}}",
    ):
        assert secrets_store.scrub(text) == text
        assert secrets_store.scrub_bare_tokens(text) == text
    scrubbed = secrets_store.scrub({"notes": ["{{secret:ATLAS_API_KEY}}"]})
    assert scrubbed["notes"] == ["{{secret:ATLAS_API_KEY}}"]


# ---------------------------------------------------------------------------
# 2. Config editor: TestClient round trip on a temp data directory
# ---------------------------------------------------------------------------

CONFIG_SECRETS = {
    "bocha": "bocha0123456789abcdef0123456789",
    "gateway": "gateway0123456789abcdef",
    "custom_one": "custom0123456789abcdef",
    "custom_two": "custom2222222222abcdef",
    "inline": "headers0123456789abcd",
    "content": "sk-live0123456789abcdef",
}
SETTINGS_SECRETS = {
    "model": "settings0123456789abcdef",
    "token": "tok_abcdefgh12345678",
}


def _write_config_tree(root: Path) -> tuple[Path, Path]:
    config_path = root / "config" / "atlas.toml"
    config_path.parent.mkdir(parents=True)
    s = CONFIG_SECRETS
    config_path.write_text(
        "# keep this comment\n"
        "[web]\n"
        f'notes = "call me at {s["content"]} please"  # contact\n'
        "[web.keys]\n"
        f'bocha = "{s["bocha"]}"  # search key\n'
        "[models.gateway]\n"
        f'api_key = "{s["gateway"]}"\n'
        "max_output_tokens = 8192\n"
        f'headers = {{ Authorization = "Bearer {s["inline"]}", X-Trace = "keepme" }}\n'
        "[[models.custom]]\n"
        'name = "one"\n'
        f'api_key = "{s["custom_one"]}"\n'
        "[[models.custom]]\n"
        'name = "two"\n'
        f'api_key = "{s["custom_two"]}"\n',
        encoding="utf-8",
    )
    settings_path = root / "data" / "user-settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({
            "custom_models": [
                {"name": "m", "api_key": SETTINGS_SECRETS["model"]},
            ],
            "tokens": [SETTINGS_SECRETS["token"]],
            "theme": "dark",
        }),
        encoding="utf-8",
    )
    return config_path, settings_path


def _config_editor_app(
    monkeypatch: pytest.MonkeyPatch, config_path: Path, settings_path: Path,
) -> FastAPI:
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(config_module, "USER_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(config_module, "reload_config", lambda: None)

    def _current_config() -> SimpleNamespace:
        text = config_path.read_text(encoding="utf-8")
        return SimpleNamespace(raw=tomllib.loads(text) if text.strip() else {})

    monkeypatch.setattr(config_module, "get_config", _current_config)
    app = FastAPI()
    app.include_router(config_editor_router.router)
    return app


def test_config_editor_reads_masked_and_saves_without_writing_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, settings_path = _write_config_tree(tmp_path)
    client = _client(_config_editor_app(monkeypatch, config_path, settings_path))

    state = client.get("/api/config/main").json()
    dumped = json.dumps(state, ensure_ascii=False)

    for secret in (*CONFIG_SECRETS.values(), *SETTINGS_SECRETS.values()):
        assert secret not in dumped
    assert "***" in state["config_text"]
    assert "# keep this comment" in state["config_text"]
    assert "max_output_tokens = 8192" in state["config_text"]
    assert "***" in state["settings_text"]

    # Save an unrelated edit while echoing every mask back untouched.
    edited = state["config_text"].replace("max_output_tokens = 8192", "max_output_tokens = 4096")
    edited += '\n[ui]\ntheme = "light"\n'
    response = client.put("/api/config/main", json={"text": edited})
    assert response.status_code == 200, response.text

    on_disk = config_path.read_text(encoding="utf-8")
    for secret in CONFIG_SECRETS.values():
        assert secret in on_disk
    assert "***" not in on_disk
    assert "max_output_tokens = 4096" in on_disk
    assert 'theme = "light"' in on_disk

    settings_response = client.put("/api/config/settings", json={"text": state["settings_text"]})
    assert settings_response.status_code == 200, settings_response.text
    saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved_settings["custom_models"][0]["api_key"] == SETTINGS_SECRETS["model"]
    assert saved_settings["tokens"] == [SETTINGS_SECRETS["token"]]

    # The next read is still a masked view of the saved document.
    refreshed = json.dumps(client.get("/api/config/main").json(), ensure_ascii=False)
    for secret in (*CONFIG_SECRETS.values(), *SETTINGS_SECRETS.values()):
        assert secret not in refreshed


def test_unparseable_config_still_hides_bare_tokens() -> None:
    secret = "sk-live0123456789abcdef"
    broken = f'api_key = "{secret}"\n[unclosed\n'

    masked = config_editor_router._mask_config_text(broken)

    assert secret not in masked
    assert "***" in masked


# ---------------------------------------------------------------------------
# 3. Diagnostics config-sources projects through the one redaction authority
# ---------------------------------------------------------------------------

def test_diagnostics_config_sources_never_echoes_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "config" / "atlas.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "[models]\n"
        'authorization = "Bearer legacyabcdef0123456789"\n'
        "[web]\n"
        'cookie = "sid=abcdef1234567890"\n'
        'dsn = "postgres://user:password0123@db/app"\n'
        'notes = "call with sk-live0123456789abcdef now"\n'
        "[agent]\n"
        "max_output_tokens = 8192\n"
        "[[accounts]]\n"
        'name = "x"\n'
        'api_key = "account0123456789abcdef"\n',
        encoding="utf-8",
    )
    settings_path = tmp_path / "data" / "user-settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({"webhook": "https://hooks.example/secret-token-0123456789"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostics_router, "CONFIG_PATH", config_path)
    monkeypatch.setattr(diagnostics_router, "USER_SETTINGS_PATH", settings_path)

    app = FastAPI()
    app.include_router(diagnostics_router.router)
    payload = _client(app).get("/api/diagnostics/config-sources").json()

    dumped = json.dumps(payload, ensure_ascii=False)
    for secret in (
        "legacyabcdef0123456789", "sid=abcdef1234567890",
        "postgres://user:password0123@db/app", "sk-live0123456789abcdef",
        "account0123456789abcdef", "secret-token-0123456789",
    ):
        assert secret not in dumped
    rows = {row["key"]: row["value"] for row in payload["sources"]}
    assert rows["models.authorization"] == "（已隐藏）"
    assert rows["web.cookie"] == "（已隐藏）"
    assert rows["web.dsn"] == "（已隐藏）"
    assert rows["webhook"] == "（已隐藏）"
    # Arrays are projected whole; the credential inside the item is still hidden.
    assert rows["accounts"][0]["api_key"] == "（已隐藏）"
    assert rows["accounts"][0]["name"] == "x"
    assert "***" in rows["web.notes"]


def test_introspect_config_projection_masks_nested_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.introspect.providers import config as config_provider

    secret = "bocha0123456789abcdef0123456789"
    account = "account0123456789abcdef"
    monkeypatch.setattr(
        config_provider, "_config",
        lambda: SimpleNamespace(
            raw={
                "web": {"keys": {"bocha": secret}},
                "accounts": [{"name": "x", "api_key": account}],
                "max_output_tokens": 8192,
            },
            base_raw={},
        ),
    )

    rows = config_provider._list_keys(None, {})

    dumped = json.dumps(rows, ensure_ascii=False)
    assert secret not in dumped
    assert account not in dumped
    values = {row["key"]: row["value"] for row in rows["keys"]}
    assert values["max_output_tokens"] == 8192
    assert values["web.keys.bocha"] != secret


# ---------------------------------------------------------------------------
# 4. Secret reveal: fail closed, keep the documented local success paths
# ---------------------------------------------------------------------------

def _reveal_app() -> FastAPI:
    app = FastAPI()
    app.include_router(secrets_router.router)
    return app


@pytest.mark.parametrize(("headers", "host"), [
    # A loopback client offering a wrong token used to be accepted.
    ({"X-Atlas-Api-Token": "wrong-token"}, "127.0.0.1"),
    # The allowed dev origin is a CORS fact, not proof of token possession.
    ({"Origin": "http://127.0.0.1:5173"}, "127.0.0.1"),
    ({"Origin": "http://127.0.0.1:5173", "X-Atlas-Api-Token": "wrong-token"}, "127.0.0.1"),
    ({"Origin": "http://localhost:4173", "X-Atlas-Api-Token": "wrong-token"}, "127.0.0.1"),
    ({"Origin": "null", "X-Atlas-Api-Token": "wrong-token"}, "127.0.0.1"),
    ({"Sec-Fetch-Site": "same-origin", "X-Atlas-Api-Token": "wrong-token"}, "127.0.0.1"),
    ({"Origin": "http://127.0.0.1:5173", "X-Atlas-Local-Confirm": "true"}, "127.0.0.1"),
    # A remote client cannot reveal even with a valid token or the local marker.
    ({"X-Atlas-Local-Confirm": "true"}, "192.0.2.9"),
    ({"X-Atlas-Api-Token": API_TOKEN}, "192.0.2.9"),
    ({"Origin": "http://127.0.0.1:5173", "X-Atlas-Api-Token": API_TOKEN}, "192.0.2.9"),
])
def test_reveal_is_denied_without_proof_of_local_token(
    headers: dict[str, str], host: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secrets_store, "reveal_secret", lambda name: "secret123")
    response = _client(_reveal_app(), host).post("/api/secrets/TEST/reveal", headers=headers)
    assert response.status_code == 403
    assert "secret123" not in response.text


@pytest.mark.parametrize(("headers", "host"), [
    ({"X-Atlas-Local-Confirm": "true"}, "127.0.0.1"),
    ({"X-Atlas-Api-Token": API_TOKEN}, "127.0.0.1"),
    ({"Origin": "http://127.0.0.1:5173", "X-Atlas-Api-Token": API_TOKEN}, "127.0.0.1"),
    ({"Sec-Fetch-Site": "same-origin", "X-Atlas-Api-Token": API_TOKEN}, "127.0.0.1"),
])
def test_reveal_succeeds_for_local_proof_and_audits_without_the_value(
    headers: dict[str, str], host: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries: list[tuple[str, dict]] = []

    class _Audit:
        def info(self, event, **fields):
            entries.append((event, fields))

        def warning(self, event, **fields):
            entries.append((event, fields))

    monkeypatch.setattr(secrets_store, "reveal_secret", lambda name: "secret123")
    monkeypatch.setattr(secrets_router, "log", _Audit())

    response = _client(_reveal_app(), host).post("/api/secrets/TEST/reveal", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"value": "secret123"}
    assert entries == [(
        "secrets.revealed",
        {"name": "TEST", "outcome": "allowed", "client": host},
    )]
    assert "secret123" not in json.dumps(entries)


# ---------------------------------------------------------------------------
# 5. Local OTel span evidence without a collector, endpoint, or SDK
# ---------------------------------------------------------------------------

def test_local_spans_record_turn_tool_model_call_with_scrubbed_attributes() -> None:
    secret = "sk-live0123456789abcdefghij"
    telemetry.clear_local_spans()

    with telemetry.turn_span("turn-1", {"prompt": f"use {secret} now"}) as current:
        assert current is None  # no provider configured: unchanged contract
        with telemetry.tool_span(
            "bash",
            {"headers": {"Authorization": f"Bearer {secret}"}, "max_output_tokens": "8192"},
            tool_call_id="call-1",
        ):
            with telemetry.model_call_span(
                "deepseek-chat", {"api_key": secret}, provider="deepseek",
            ):
                pass

    # The ring appends on completion (inner-first) but local_spans() reports start
    # order, which is what a trace reader expects.
    rows = telemetry.local_spans()
    assert [row["name"] for row in rows] == ["atlas.turn", "atlas.tool", "atlas.model_call"]
    assert [row["kind"] for row in rows] == ["turn", "tool", "model_call"]
    turn, tool, call = rows
    assert turn["attributes"]["turn.id"] == "turn-1"
    assert tool["attributes"]["tool.name"] == "bash"
    assert tool["attributes"]["tool.call_id"] == "call-1"
    assert tool["attributes"]["max_output_tokens"] == "8192"
    assert call["attributes"]["model.name"] == "deepseek-chat"
    assert call["attributes"]["model.provider"] == "deepseek"
    # A nested span shares the root trace and points at its parent.
    assert tool["parent_span_id"] == turn["span_id"]
    assert call["parent_span_id"] == tool["span_id"]
    assert {row["trace_id"] for row in rows} == {turn["trace_id"]}
    assert all(row["status"] == "ok" for row in rows)
    assert secret not in json.dumps(rows, ensure_ascii=False)


def test_local_spans_limit_keeps_the_newest_starts() -> None:
    telemetry.clear_local_spans()
    for index in range(4):
        with telemetry.tool_span("bash", {"index": index}):
            pass

    latest = telemetry.local_spans(limit=2)

    assert [row["attributes"]["index"] for row in latest] == [2, 3]
    assert [row["attributes"]["index"] for row in telemetry.local_spans(limit=0)] == []


def test_local_spans_record_errors_with_scrubbed_messages() -> None:
    secret = "sk-live0123456789abcdefghij"
    telemetry.clear_local_spans()

    with pytest.raises(ValueError, match="boom"):
        with telemetry.model_call_span("deepseek-chat", {"api_key": secret}):
            raise ValueError(f"boom with {secret}")

    record = telemetry.local_spans()[-1]
    assert record["status"] == "error"
    assert record["error"]["type"] == "ValueError"
    assert secret not in record["error"]["message"]
    assert "boom" in record["error"]["message"]


def test_local_jsonl_export_is_opt_in_and_scrubbed(tmp_path: Path) -> None:
    path = tmp_path / "telemetry" / "spans.jsonl"
    secret = "sk-live0123456789abcdefghij"
    telemetry.configure_local_spans(jsonl=False, path=path)

    with telemetry.tool_span("bash", {"api_key": secret}):
        pass

    assert not path.exists()  # writing is an explicit switch

    telemetry.configure_local_spans(jsonl=True, path=path)
    with telemetry.turn_span("turn-1", {"prompt": f"use {secret} now"}):
        with telemetry.tool_span(
            "bash", {"headers": {"Authorization": f"Bearer {secret}"}}, tool_call_id="call-1",
        ):
            pass

    text = path.read_text(encoding="utf-8")
    assert secret not in text
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    # JSONL is append-on-completion: the inner tool span closes before the turn.
    assert [row["kind"] for row in rows] == ["tool", "turn"]
    tool_row, turn_row = rows
    assert tool_row["parent_span_id"] == turn_row["span_id"]
    assert tool_row["attributes"]["tool.call_id"] == "call-1"
    assert tool_row["attributes"]["headers"]["Authorization"] != f"Bearer {secret}"
    assert "***" in text
    # The memory ring saw the disabled-export span as well; the file did not.
    memory = telemetry.local_spans()
    assert len(memory) == 3
    assert [row["kind"] for row in memory] == ["tool", "turn", "tool"]  # start order


def test_local_span_memory_is_bounded() -> None:
    telemetry.configure_local_spans(memory_limit=3)
    telemetry.clear_local_spans()

    for index in range(5):
        with telemetry.tool_span("bash", {"index": index}):
            pass

    rows = telemetry.local_spans()
    assert len(rows) == 3
    assert [row["attributes"]["index"] for row in rows] == [2, 3, 4]


def test_telemetry_degrades_without_endpoint_sdk_or_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setitem(telemetry._state, "tracer", None)
    monkeypatch.setitem(telemetry._state, "session_tracer", None)
    telemetry.shutdown()
    telemetry.clear_local_spans()

    status = telemetry.setup_telemetry()
    assert status["enabled"] is False
    assert telemetry.is_enabled() is False
    assert telemetry._state["provider"] is None  # no provider = no exporter, no thread

    with telemetry.turn_span("turn-1") as current:
        assert current is None
    assert telemetry.local_spans()[-1]["name"] == "atlas.turn"

    # An endpoint with no SDK installed cannot raise and cannot stop local evidence.
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    status = telemetry.setup_telemetry("http://127.0.0.1:9/v1/traces")
    assert status["enabled"] is False
    assert "missing dependency" in status["reason"]
    with telemetry.tool_span("bash") as current:
        assert current is None
    assert telemetry.local_spans()[-1]["name"] == "atlas.tool"

    # An unreachable/broken collector (simulated by a tracer that raises) is contained.
    class _BrokenTracer:
        def start_as_current_span(self, name):
            raise RuntimeError("collector down")

    monkeypatch.setitem(telemetry._state, "tracer", _BrokenTracer())
    with telemetry.model_call_span("deepseek-chat") as current:
        assert current is None
    assert telemetry.local_spans()[-1]["kind"] == "model_call"


def test_local_span_status_is_exposed_without_enabling_network_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    telemetry.shutdown()
    status = telemetry.status()
    local = status["local"]

    assert local["schema"] == "atlas.span.v1"
    assert local["jsonl_enabled"] is False
    assert local["jsonl_path"].endswith(str(Path("data") / "telemetry" / "spans.jsonl"))
    # No endpoint configured means the OTLP side stays inert; local does not.
    assert status["enabled"] is False


def test_otel_attributes_coerce_nested_structures_without_leaking() -> None:
    secret = "sk-live0123456789abcdefghij"

    scrubbed = telemetry._scrub_attributes({
        "headers": {"Authorization": f"Bearer {secret}"},
        "accounts": [{"api_key": secret}],
        "max_output_tokens": "8192",
    })
    exported = telemetry._otel_attributes(scrubbed)

    assert secret not in json.dumps(exported, ensure_ascii=False)
    assert scrubbed["headers"]["Authorization"] != f"Bearer {secret}"
    assert scrubbed["max_output_tokens"] == "8192"
    assert isinstance(exported["headers"], str)  # nested table serialised, not dropped
    assert "***" in exported["headers"]
    assert isinstance(exported["accounts"], str)


def test_local_spans_survive_when_opentelemetry_import_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    monkeypatch.setitem(telemetry._state, "tracer", None)
    telemetry.clear_local_spans()

    with telemetry.tool_span("bash", {"api_key": "sk-live0123456789abcdefghij"}):
        pass

    rows = telemetry.local_spans()
    assert len(rows) == 1
    assert rows[0]["name"] == "atlas.tool"
    assert "sk-live" not in json.dumps(rows)


def test_expert_overlay_status_masks_config_and_save_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The expert overlay is a second atlas.toml; its status route must mask too.

    ``GET /api/expert-mode`` used to echo ``~/.atlas-expert/config.toml``
    verbatim, so a provider key written into the overlay was readable by any
    client that could call the status route. The same mask/restore pair as the
    main config editor now applies, and every mutation response goes through it.
    """
    from atlas import expert_mode
    from atlas.api import expert_mode_router

    pack = tmp_path / "expert-pack"
    pack.mkdir()
    overlay = pack / "config.toml"
    secret = "expert0123456789abcdef"
    overlay.write_text(
        f'[models]\napi_key = "{secret}"\nmax_output_tokens = 8192\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(expert_mode, "pack_dir", lambda raw=None: pack)
    monkeypatch.setattr(expert_mode, "is_enabled", lambda: True)
    monkeypatch.setattr(expert_mode, "list_items", lambda: {})
    monkeypatch.setattr(expert_mode, "git_status", lambda: {})

    async def _noop() -> None:
        return None

    monkeypatch.setattr(expert_mode, "apply_runtime", _noop)

    app = FastAPI()
    app.include_router(expert_mode_router.router)
    client = TestClient(app)

    state = client.get("/api/expert-mode").json()
    dumped = json.dumps(state, ensure_ascii=False)
    assert secret not in dumped
    assert "***" in state["config_text"]
    assert "max_output_tokens = 8192" in state["config_text"]

    edited = state["config_text"].replace("max_output_tokens = 8192", "max_output_tokens = 4096")
    response = client.put("/api/expert-mode/overlay", json={"config_text": edited})
    assert response.status_code == 200, response.text
    on_disk = overlay.read_text(encoding="utf-8")
    assert secret in on_disk
    assert "***" not in on_disk
    assert "max_output_tokens = 4096" in on_disk
    assert secret not in json.dumps(response.json(), ensure_ascii=False)
