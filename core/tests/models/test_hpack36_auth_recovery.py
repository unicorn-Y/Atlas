"""HPACK-36 — auth recovery: transient 401 retry, one refresh per episode, 403 rules.

Unit coverage uses the real pool over an in-memory credential store with an
injected sleep/clock. The loopback acceptance at the bottom drives a real
``ThreadingHTTPServer`` with real ``httpx`` requests:

* a key that answers 401 once and then 200 → ``retry_same`` and the second
  request succeeds on the *same* key without rotating;
* a key that answers 401 persistently → the second 401 rotates to key2 and the
  request on key2 succeeds. The server records the Authorization header of
  every request so "same key" vs "different key" is asserted exactly.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from atlas import config
from atlas.config import save_user_settings
from atlas.models.credential_pool import (
    EXHAUSTED_TTL_401_SECONDS,
    AuthRecoveryAction,
    AuthRecoveryState,
    CredentialPool,
    is_entitlement_403,
)

pytestmark = pytest.mark.unit

PID = "anthropic"


class FakeClock:
    def __init__(self, start: float = 500_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeStore:
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    def get(self, account: str) -> str | None:
        return self._secrets.get(account)

    def set(self, account: str, value: str) -> None:
        self._secrets[account] = value

    def delete(self, account: str) -> None:
        self._secrets.pop(account, None)


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")


def make_pool(key_ids: list[str]) -> tuple[CredentialPool, FakeClock]:
    clock = FakeClock()
    store = FakeStore()
    save_user_settings({
        "providers": {PID: {"keys": [{"id": key_id, "label": key_id} for key_id in key_ids]}},
    })
    for key_id in key_ids:
        store.set(f"atlas.provider.{PID}.key.{key_id}", f"sk-secret-{key_id}")
    return CredentialPool(PID, store=store, now=clock), clock


def entry(pool: CredentialPool, key_id: str):
    return next(item for item in pool.entries() if item.id == key_id)


# ---------------------------------------------------------------------------
# Episode behaviour on the real pool
# ---------------------------------------------------------------------------


def test_first_401_is_transient_then_a_persistent_401_rotates() -> None:
    pool, clock = make_pool(["k1", "k2"])
    sleeps: list[float] = []
    state = AuthRecoveryState(sleep=sleeps.append, clock=clock)

    assert pool.select(model="modelA").id == "k1"
    first = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1", model="modelA")
    assert first.action is AuthRecoveryAction.retry_same
    assert first.reason == "transient_401" and first.transient
    assert first.waited_s == 5.0 and sleeps == [5.0]
    k1 = entry(pool, "k1")
    assert k1.last_status is None and k1.cooldown_until is None

    second = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1", model="modelA")
    assert second.action is AuthRecoveryAction.rotate
    assert second.entry is not None and second.entry.id == "k2"
    k1 = entry(pool, "k1")
    assert k1.last_status == "exhausted"
    assert k1.cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS
    assert sleeps == [5.0]  # no second wait: it rotated


def test_episode_idle_starts_a_new_transient_401_episode() -> None:
    pool, clock = make_pool(["k1"])
    sleeps: list[float] = []
    state = AuthRecoveryState(sleep=sleeps.append, clock=clock)

    first = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1")
    assert first.action is AuthRecoveryAction.retry_same

    clock.advance(121.0)  # past the 120 s episode idle window
    again = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1")
    assert again.action is AuthRecoveryAction.retry_same
    assert again.reason == "transient_401"

    # Same episode, second 401, no sibling key left: hard failure surfaced.
    final = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1")
    assert final.action is AuthRecoveryAction.fail
    assert final.reason == "auth_persistent"


def test_entitlement_403_fails_fast_without_refresh_or_rotation() -> None:
    class RecordingPool:
        provider = PID

        def __init__(self, pool: CredentialPool) -> None:
            self._pool = pool
            self.refresh_calls: list[dict] = []
            self.rotate_calls: list[dict] = []

        def entries(self):
            return self._pool.entries()

        def try_refresh_matching(self, **kwargs):
            self.refresh_calls.append(kwargs)
            return None

        def mark_exhausted_and_rotate(self, **kwargs):
            self.rotate_calls.append(kwargs)
            return None

    base, _clock = make_pool(["k1", "k2"])
    pool = RecordingPool(base)
    state = AuthRecoveryState(sleep=lambda _s: None)

    result = state.recover(
        pool, status_code=403,
        error_context={"message": "The model is not supported for this account"},
    )
    assert result.action is AuthRecoveryAction.fail
    assert result.reason == "entitlement_403"
    assert pool.refresh_calls == [] and pool.rotate_calls == []

    by_reason = state.recover(
        pool, status_code=403, failure_reason="model_entitlement",
    )
    assert by_reason.action is AuthRecoveryAction.fail
    assert pool.refresh_calls == [] and pool.rotate_calls == []


def test_entitlement_detection_shape() -> None:
    assert is_entitlement_403(403, {"failure_reason": "model_entitlement"}) is True
    assert is_entitlement_403(403, {"message": "requires a subscription"}) is True
    assert is_entitlement_403(403, {"message": "invalid api key"}) is False
    assert is_entitlement_403(401, {"message": "requires a subscription"}) is False


def test_refresh_success_retries_same_without_rotation() -> None:
    refreshed_entry = SimpleNamespace(id="k1-refreshed", runtime_api_key="sk-refreshed")

    class RefreshingPool:
        provider = PID

        def __init__(self, pool: CredentialPool) -> None:
            self._pool = pool
            self.rotate_calls: list[dict] = []

        def entries(self):
            return self._pool.entries()

        def try_refresh_matching(self, **_kwargs):
            return refreshed_entry

        def mark_exhausted_and_rotate(self, **kwargs):
            self.rotate_calls.append(kwargs)
            return None

    base, _clock = make_pool(["k1", "k2"])
    pool = RefreshingPool(base)
    result = AuthRecoveryState(sleep=lambda _s: None).recover(
        pool, status_code=401, api_key_hint="sk-secret-k1",
    )
    assert result.action is AuthRecoveryAction.retry_same
    assert result.reason == "refreshed"
    assert result.refreshed is refreshed_entry
    assert result.waited_s == 0.0
    assert pool.rotate_calls == []


def test_non_auth_status_is_not_a_recovery_decision() -> None:
    pool, _clock = make_pool(["k1", "k2"])
    result = AuthRecoveryState().recover(pool, status_code=429)
    assert result.action is AuthRecoveryAction.fail
    assert result.reason == "not_an_auth_failure"


def test_non_entitlement_403_rotates() -> None:
    pool, clock = make_pool(["k1", "k2"])
    pool.select()
    result = AuthRecoveryState(sleep=lambda _s: None).recover(
        pool, status_code=403, api_key_hint="sk-secret-k1",
    )
    assert result.action is AuthRecoveryAction.rotate
    assert result.entry.id == "k2"
    assert entry(pool, "k1").cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS


# ---------------------------------------------------------------------------
# Real loopback acceptance
# ---------------------------------------------------------------------------


class _AuthServer:
    """transient key1: 401 once then 200; persistent key1: always 401; key2: 200."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self._counts: dict[tuple[str, str], int] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def auths(self, model: str) -> list[str]:
        return [auth for name, auth in self.requests if name == model]

    def __enter__(self) -> "_AuthServer":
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
                key = authorization.removeprefix("Bearer ")
                outer.requests.append((model, authorization))
                count_key = (model, key)
                outer._counts[count_key] = outer._counts.get(count_key, 0) + 1
                if model == "persistent":
                    status = 401 if key == "sk-secret-k1" else 200
                else:  # transient: the first request on key1 is refused
                    status = 401 if (key == "sk-secret-k1" and outer._counts[count_key] == 1) else 200
                body = (
                    {"error": {"message": "authentication required", "type": "authentication_error"}}
                    if status == 401 else
                    {"id": "cmpl-1", "object": "chat.completion",
                     "choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": "ok"}}]}
                )
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args) -> None:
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


def test_loopback_transient_401_retries_the_same_key() -> None:
    pool, _clock = make_pool(["k1", "k2"])
    sleeps: list[float] = []
    state = AuthRecoveryState(sleep=sleeps.append)

    with _AuthServer() as server:
        first = pool.select(model="transient")
        assert first is not None and first.id == "k1"
        assert _post(server.base_url, "transient", first.runtime_api_key).status_code == 401

        decision = state.recover(pool, status_code=401, api_key_hint=first.runtime_api_key)
        assert decision.action is AuthRecoveryAction.retry_same
        assert decision.waited_s == 5.0 and sleeps == [5.0]

        retry_key = decision.entry.runtime_api_key if decision.entry is not None else first.runtime_api_key
        assert retry_key == "sk-secret-k1"
        assert _post(server.base_url, "transient", retry_key).status_code == 200

        # Same key both times: the transient 401 never rotated the pool.
        assert server.auths("transient") == ["Bearer sk-secret-k1", "Bearer sk-secret-k1"]

    k1 = entry(pool, "k1")
    assert k1.last_status is None and k1.cooldown_until is None
    assert entry(pool, "k2").request_count == 0


def test_loopback_persistent_401_rotates_to_the_second_key() -> None:
    pool, clock = make_pool(["k1", "k2"])
    state = AuthRecoveryState(sleep=lambda _s: None)

    with _AuthServer() as server:
        assert pool.select(model="persistent").id == "k1"
        assert _post(server.base_url, "persistent", "sk-secret-k1").status_code == 401
        first = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1")
        assert first.action is AuthRecoveryAction.retry_same

        assert _post(server.base_url, "persistent", "sk-secret-k1").status_code == 401
        second = state.recover(pool, status_code=401, api_key_hint="sk-secret-k1")
        assert second.action is AuthRecoveryAction.rotate

        rotated = second.entry
        assert rotated is not None and rotated.id == "k2"
        assert _post(server.base_url, "persistent", rotated.runtime_api_key).status_code == 200

        assert server.auths("persistent") == [
            "Bearer sk-secret-k1", "Bearer sk-secret-k1", "Bearer sk-secret-k2",
        ]

    k1 = entry(pool, "k1")
    assert k1.last_status == "exhausted"
    assert k1.cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS
    assert pool.current() is not None and pool.current().id == "k2"