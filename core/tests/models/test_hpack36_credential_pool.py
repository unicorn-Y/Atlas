"""HPACK-36 — multi-key credential pool: strategies, choose/commit, model cooldowns.

Storage stays Atlas's own (settings key metadata + an in-memory credential
store injected through the pool's ``store=`` seam; no plaintext file). The
loopback acceptance at the bottom uses a real ``ThreadingHTTPServer`` on
127.0.0.1:0 and real ``httpx`` requests — nothing is mocked:

* ``modelA`` + ``key1`` -> 429 (``Retry-After: 0``), ``modelA`` + ``key2`` -> 200,
  ``modelB`` + ``key1`` -> 200;
* the 429 benches only ``(key1, modelA)``, selection rotates to ``key2`` for
  ``modelA`` and still hands ``key1`` to ``modelB``.
"""

from __future__ import annotations

import json
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas import config
from atlas.config import load_user_settings, save_user_settings
from atlas.models.credential_pool import (
    EXHAUSTED_TTL_401_SECONDS,
    EXHAUSTED_TTL_429_SECONDS,
    EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS,
    CredentialPool,
    CustomEntryPool,
)
from atlas.models.credential_pool import cooldown as breaker

pytestmark = pytest.mark.unit

PID = "deepseek"


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeStore:
    """In-memory credential store (storage collaborator, not an HTTP mock)."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    def get(self, account: str) -> str | None:
        return self._secrets.get(account)

    def set(self, account: str, value: str) -> None:
        self._secrets[account] = value

    def delete(self, account: str) -> None:
        self._secrets.pop(account, None)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Temp settings file + empty process breaker for every test."""
    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    breaker.clear()
    yield
    breaker.clear()


def make_pool(
    key_ids: list[str],
    *,
    pid: str = PID,
    strategy: str = "fill_first",
    clock: FakeClock | None = None,
    store: FakeStore | None = None,
    rng: random.Random | None = None,
) -> tuple[CredentialPool, FakeClock, FakeStore]:
    clock = clock or FakeClock()
    store = store or FakeStore()
    save_user_settings({
        "providers": {
            pid: {
                "keys": [
                    {"id": key_id, "label": f"key-{index + 1}"}
                    for index, key_id in enumerate(key_ids)
                ],
            },
        },
        "selected_model": "keep-me",
    })
    for key_id in key_ids:
        store.set(f"atlas.provider.{pid}.key.{key_id}", f"sk-secret-{key_id}")
    return CredentialPool(pid, strategy=strategy, store=store, now=clock, rng=rng), clock, store


def settings_key_row(key_id: str, pid: str = PID) -> dict:
    rows = load_user_settings()["providers"][pid]["keys"]
    return next(row for row in rows if row["id"] == key_id)


def entry(pool: CredentialPool, key_id: str):
    return next(item for item in pool.entries() if item.id == key_id)


# ---------------------------------------------------------------------------
# Selection strategies and choose/commit
# ---------------------------------------------------------------------------


def test_fill_first_choose_commit_and_peek() -> None:
    pool, _clock, _store = make_pool(["k1", "k2"])
    assert [item.id for item in pool.entries()] == ["k1", "k2"]

    chosen = pool.choose(model="modelA")
    assert chosen is not None and chosen.id == "k1"
    assert chosen.request_count == 0  # choose never counts
    assert pool.peek(model="modelA").id == "k1"

    committed = pool.commit("k1", model="modelA")
    assert committed is not None and committed.request_count == 1
    assert pool.peek(model="modelA").id == "k1"
    assert settings_key_row("k1")["request_count"] == 1

    assert pool.select(model="modelA").id == "k1"
    assert entry(pool, "k1").request_count == 2
    assert pool.commit("missing-key") is None


def test_round_robin_strategy_rotates_the_order() -> None:
    pool, _clock, _store = make_pool(["k1", "k2", "k3"], strategy="round_robin")
    assert pool.strategy == "round_robin"
    assert [pool.select().id for _ in range(4)] == ["k1", "k2", "k3", "k1"]
    assert [item.id for item in pool.entries()] == ["k2", "k3", "k1"]
    assert entry(pool, "k1").request_count == 2
    assert entry(pool, "k2").request_count == 1


def test_least_used_uses_the_request_counter() -> None:
    pool, _clock, _store = make_pool(["k1", "k2"])
    pool.select()
    pool.select()  # k1 twice
    pool.commit("k2")  # k2 once
    pool.set_strategy("least_used")
    assert pool.choose().id == "k2"


def test_random_strategy_is_deterministic_with_an_injected_seed() -> None:
    first, _c1, _s1 = make_pool(["k1", "k2", "k3"], strategy="random", rng=random.Random(11))
    second, _c2, _s2 = make_pool(["k1", "k2", "k3"], strategy="random", rng=random.Random(11))
    picks_first = [first.choose().id for _ in range(8)]
    picks_second = [second.choose().id for _ in range(8)]
    assert picks_first == picks_second
    assert set(picks_first) == {"k1", "k2", "k3"}


def test_unsupported_strategy_falls_back_to_fill_first() -> None:
    pool, _clock, _store = make_pool(["k1", "k2"], strategy="not-a-strategy")
    assert pool.strategy == "fill_first"
    assert pool.set_strategy("random") == "random"


# ---------------------------------------------------------------------------
# Per-(credential, model) cooldown and recovery decisions
# ---------------------------------------------------------------------------


def test_recover_from_failure_429_is_model_scoped_and_rotates() -> None:
    pool, clock, _store = make_pool(["k1", "k2"])
    assert pool.select(model="modelA").id == "k1"

    decision = pool.recover_from_failure(429, model="modelA", api_key_hint="sk-secret-k1")
    assert decision.action == "rotate" and decision.should_rotate
    assert decision.reason == "rate_limit" and decision.model_scoped is True
    assert decision.entry is not None and decision.entry.id == "k2"

    k1 = entry(pool, "k1")
    assert k1.last_status is None and k1.cooldown_until is None  # credential-wide state untouched
    assert k1.model_cooldowns == {"modelA": clock() + EXHAUSTED_TTL_429_SECONDS}
    assert settings_key_row("k1")["model_cooldowns"]["modelA"] == clock() + EXHAUSTED_TTL_429_SECONDS

    assert pool.select(model="modelA").id == "k2"
    assert pool.select(model="modelB").id == "k1"  # sibling model keeps the key
    assert pool.has_available(model="modelB")


def test_recover_from_failure_auth_and_billing_bench_the_credential() -> None:
    pool, clock, _store = make_pool(["k1", "k2", "k3"])
    assert pool.select().id == "k1"

    auth = pool.recover_from_failure(401, model="modelA", api_key_hint="sk-secret-k1")
    assert auth.action == "rotate" and auth.entry.id == "k2"
    k1 = entry(pool, "k1")
    assert k1.last_status == "exhausted"
    assert k1.cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS

    billing = pool.recover_from_failure(402, failure_reason="billing", api_key_hint="sk-secret-k2")
    assert billing.action == "rotate" and billing.entry.id == "k3"
    k2 = entry(pool, "k2")
    assert k2.last_status == "exhausted"
    assert k2.cooldown_until == clock() + EXHAUSTED_TTL_429_SECONDS

    # The last key has nowhere to rotate to; the caller is told to fail this route.
    last = pool.recover_from_failure(401, api_key_hint="sk-secret-k3")
    assert last.action == "fail" and last.entry is None
    assert entry(pool, "k3").cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS


def test_recover_from_failure_transient_and_format_do_not_bench() -> None:
    pool, _clock, _store = make_pool(["k1", "k2"])
    pool.select()
    transient = pool.recover_from_failure(503, model="modelA", api_key_hint="sk-secret-k1")
    assert transient.action == "retry_same" and transient.retryable
    assert entry(pool, "k1").last_status is None

    malformed = pool.recover_from_failure(400, model="modelA", api_key_hint="sk-secret-k1")
    assert malformed.action == "fail" and malformed.should_rotate is False
    assert entry(pool, "k1").last_status is None


def test_token_is_blocked_is_model_aware() -> None:
    pool, _clock, _store = make_pool(["k1", "k2"])
    pool.select(model="modelA")
    pool.recover_from_failure(429, model="modelA", api_key_hint="sk-secret-k1")

    assert pool.token_is_blocked("sk-secret-k1", model="modelA") is True
    assert pool.token_is_blocked("sk-secret-k1", model="modelB") is False
    assert pool.token_is_blocked("sk-secret-k2", model="modelA") is False
    assert pool.token_is_blocked("sk-unknown", model="modelA") is False


# ---------------------------------------------------------------------------
# Custom endpoint keys never mix with a provider pool
# ---------------------------------------------------------------------------


def test_custom_entries_are_entry_scoped_and_isolated() -> None:
    provider_pool, _clock, store = make_pool(["k1", "k2"])
    custom = CustomEntryPool(store=store)
    custom_route = custom.register(
        "local-lab", model="lab-model", base_url="http://127.0.0.1:8123/v1",
        api_key="sk-custom-lab",
    )

    assert custom.select("lab-model") is custom_route
    assert custom.select("modelA") is None
    assert custom.api_key_for(custom_route) == "sk-custom-lab"
    assert custom.route_for("lab-model", provider_pool=provider_pool) is custom_route
    assert custom.route_for("modelA", provider_pool=provider_pool) is None

    # The provider pool still owns exactly its own keys and keys the same store.
    assert [item.id for item in provider_pool.entries()] == ["k1", "k2"]
    assert provider_pool.select(model="modelA").runtime_api_key == "sk-secret-k1"
    assert custom.api_key_for(custom_route) != "sk-secret-k1"

    # A second entry cannot steal an already-registered model's key.
    with pytest.raises(ValueError):
        custom.register("other", model="lab-model", base_url="http://127.0.0.1:9000/v1")

    # No secret reaches settings.
    assert "sk-custom-lab" not in json.dumps(load_user_settings())


# ---------------------------------------------------------------------------
# Process breaker (the fallback_cooldown replacement): credential-aware
# ---------------------------------------------------------------------------


def test_process_breaker_separates_credentials_and_models(monkeypatch) -> None:
    now = {"value": 100.0}
    monkeypatch.setattr(breaker.time, "monotonic", lambda: now["value"])
    breaker.clear()

    assert breaker.record_failure("modelA", credential_id="k1") is False
    assert breaker.record_failure("modelA", credential_id="k1") is False
    assert breaker.record_failure("modelA", credential_id="k1") is True  # 3 consecutive
    assert breaker.is_cooling("modelA", "k1") is True
    assert breaker.is_cooling("modelA", "k2") is False
    # A benched key does not hide a healthy sibling at the coarse model check.
    assert breaker.is_cooling("modelA") is False
    assert breaker.is_cooling("modelB") is False

    now["value"] += 61.0
    assert breaker.is_cooling("modelA", "k1") is False


def test_process_breaker_model_level_and_success_independence(monkeypatch) -> None:
    now = {"value": 500.0}
    monkeypatch.setattr(breaker.time, "monotonic", lambda: now["value"])
    breaker.clear()

    assert breaker.record_failure("modelB") is False
    assert breaker.record_failure("modelB") is False
    assert breaker.record_failure("modelB") is True
    assert breaker.is_cooling("modelB") is True
    assert breaker.is_cooling("modelB", "k1") is False  # model slot only
    breaker.record_success("modelB")
    assert breaker.is_cooling("modelB") is False

    breaker.cool("modelA", 60.0, credential_id="k1")
    breaker.cool("modelA", 60.0, credential_id="k2")
    breaker.cool("modelA", 60.0)
    assert breaker.is_cooling("modelA") is True
    assert breaker.is_cooling("modelA", "k1") is True
    breaker.record_success("modelA")
    assert breaker.is_cooling("modelA") is False
    assert breaker.is_cooling("modelA", "k1") is True  # sibling slot survives
    assert breaker.is_cooling("modelA", "k2") is True
    breaker.record_success("modelA", credential_id="k1")
    assert breaker.is_cooling("modelA", "k1") is False
    assert breaker.is_cooling("modelA", "k2") is True
    assert breaker.snapshot()["modelA"]["k2"] > now["value"]


# ---------------------------------------------------------------------------
# Real loopback acceptance: dual key, 429 rotation, model isolation
# ---------------------------------------------------------------------------


class _DualKeyServer:
    """Real HTTP server: modelA+key1=429, modelA+key2=200, modelB+key1=200."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "_DualKeyServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    payload = {}
                model = str(payload.get("model") or "")
                authorization = str(self.headers.get("Authorization") or "")
                outer.requests.append((model, authorization))
                key = authorization.removeprefix("Bearer ")
                status = 429 if (model == "modelA" and key == "sk-secret-k1") else 200
                body = (
                    {"error": {"message": "rate limited", "type": "rate_limit_error"}}
                    if status == 429 else
                    {"id": "cmpl-1", "object": "chat.completion",
                     "choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": "ok"}}],
                     "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}
                )
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                if status == 429:
                    self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args) -> None:  # keep test output clean
                return

        return Handler


def _post(base_url: str, model: str, key: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {key}"},
        timeout=10.0,
        trust_env=False,  # loopback only: never through the operator's proxy
    )


def test_loopback_dual_key_rotation_cools_only_the_failed_model() -> None:
    pool, clock, _store = make_pool(["k1", "k2"])

    with _DualKeyServer() as server:
        first = pool.select(model="modelA")
        assert first is not None and first.id == "k1"
        response = _post(server.base_url, "modelA", first.runtime_api_key)
        assert response.status_code == 429

        decision = pool.recover_from_failure(
            429, model="modelA", api_key_hint=first.runtime_api_key,
        )
        assert decision.should_rotate and decision.entry.id == "k2"

        second = pool.select(model="modelA")
        assert second is not None and second.id == "k2"
        assert _post(server.base_url, "modelA", second.runtime_api_key).status_code == 200

        sibling = pool.select(model="modelB")
        assert sibling is not None and sibling.id == "k1"  # only (k1, modelA) cooled
        assert _post(server.base_url, "modelB", sibling.runtime_api_key).status_code == 200

        assert server.requests == [
            ("modelA", "Bearer sk-secret-k1"),
            ("modelA", "Bearer sk-secret-k2"),
            ("modelB", "Bearer sk-secret-k1"),
        ]

    # Config state: exactly one model cooldown on key1, none on key2.
    k1 = entry(pool, "k1")
    assert k1.last_status is None
    assert k1.model_cooldowns == {"modelA": clock() + EXHAUSTED_TTL_429_SECONDS}
    k2 = entry(pool, "k2")
    assert k2.last_status is None and k2.model_cooldowns == {}
    row = settings_key_row("k1")
    assert set(row["model_cooldowns"]) == {"modelA"}
    assert "sk-secret" not in json.dumps(load_user_settings())


def test_loopback_recovered_key_is_usable_again_after_cooldown() -> None:
    pool, clock, _store = make_pool(["k1", "k2"])
    with _DualKeyServer() as server:
        assert _post(server.base_url, "modelA", pool.select(model="modelA").runtime_api_key).status_code == 429
        pool.recover_from_failure(429, model="modelA", api_key_hint="sk-secret-k1")
        assert pool.select(model="modelA").id == "k2"

        clock.advance(EXHAUSTED_TTL_429_SECONDS + 1)
        assert pool.select(model="modelA").id == "k1"
        assert _post(server.base_url, "modelA", "sk-secret-k1").status_code == 429

        # key1 is healthy for the sibling model the whole time.
        assert _post(server.base_url, "modelB", "sk-secret-k1").status_code == 200