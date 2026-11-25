"""HPACK-23 / E-20 — multi-provider webhook auth, rate limit and replay guard."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import webhook_router as router_module
from atlas.webhooks import DeliveryStore
from atlas.webhooks.providers import (
    GenericHmacV2Provider,
    GitLabWebhookProvider,
    LinearWebhookProvider,
    ProviderRegistry,
    hmac_sha256_hex,
)

pytestmark = pytest.mark.unit

NOW = 1_700_000_000.0
CLOCK = lambda: NOW  # noqa: E731 - fixed server clock makes freshness deterministic


def _registry(**overrides) -> ProviderRegistry:
    registry = ProviderRegistry()
    registry.register(GitLabWebhookProvider(
        secret=overrides.get("gitlab_secret", "gl-secret"),
        signing_secret=overrides.get("gitlab_signing_secret", ""),
        clock=CLOCK))
    registry.register(LinearWebhookProvider(
        secret=overrides.get("linear_secret", "lin-secret"), clock=CLOCK))
    registry.register(GenericHmacV2Provider(
        secret=overrides.get("generic_secret", "gen-secret"), clock=CLOCK))
    return registry


def _client(monkeypatch, tmp_path, registry: ProviderRegistry):
    store = DeliveryStore(tmp_path / "deliveries.sqlite3", max_records=500,
                          ttl_seconds=3600)
    delivered: list = []

    async def dispatcher(delivery):
        delivered.append(delivery)
        return {"matched": 1, "fired": [{"automation_id": "ci"}], "errors": []}

    monkeypatch.setattr(router_module, "get_webhook_delivery_store", lambda: store)
    monkeypatch.setattr(router_module, "get_webhook_dispatcher", lambda: dispatcher)
    monkeypatch.setattr(router_module, "get_webhook_registry", lambda: registry)
    app = FastAPI()
    app.include_router(router_module.router)
    return TestClient(app), delivered


def _json_headers(**extra) -> dict[str, str]:
    return {"content-type": "application/json", **extra}


# ---------------------------------------------------------------------------
# GitLab
# ---------------------------------------------------------------------------


def test_gitlab_token_delivery_and_duplicate(monkeypatch, tmp_path) -> None:
    client, delivered = _client(monkeypatch, tmp_path, _registry())
    body = json.dumps({"object_kind": "push"}).encode()
    headers = _json_headers(**{
        "x-gitlab-token": "gl-secret",
        "x-gitlab-event": "Push Hook",
        "x-gitlab-event-uuid": "gl-1",
    })
    response = client.post(router_module.GITLAB_WEBHOOK_PATH, content=body, headers=headers)
    assert response.status_code == 202, response.text
    assert response.json()["provider"] == "gitlab"
    assert delivered[0].delivery_id == "gl-1" and delivered[0].event == "Push Hook"

    replay = client.post(router_module.GITLAB_WEBHOOK_PATH, content=body, headers=headers)
    assert replay.status_code == 202 and replay.json()["status"] == "duplicate"
    assert len(delivered) == 1

    wrong = client.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                        headers={**headers, "x-gitlab-token": "nope",
                                 "x-gitlab-event-uuid": "gl-2"})
    assert wrong.status_code == 401
    assert len(delivered) == 1


def test_gitlab_optional_body_hmac(monkeypatch, tmp_path) -> None:
    client, delivered = _client(
        monkeypatch, tmp_path,
        _registry(gitlab_signing_secret="gl-signing"))
    body = json.dumps({"object_kind": "push"}).encode()
    signature = hmac_sha256_hex("gl-signing", body)
    headers = _json_headers(**{
        "x-gitlab-token": "gl-secret",
        "x-gitlab-event": "Push Hook",
        "x-gitlab-event-uuid": "gl-hmac-1",
        "x-gitlab-signature": signature,
    })
    assert client.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                       headers=headers).status_code == 202
    bad = client.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                      headers={**headers, "x-gitlab-signature": "0" * 64,
                               "x-gitlab-event-uuid": "gl-hmac-2"})
    assert bad.status_code == 401
    assert len(delivered) == 1


def test_gitlab_unconfigured_secret_fails_closed(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("ATLAS_GITLAB_WEBHOOK_SECRET", raising=False)
    registry = ProviderRegistry([GitLabWebhookProvider(clock=CLOCK)])
    client, delivered = _client(monkeypatch, tmp_path, registry)
    body = b'{"object_kind": "push"}'
    headers = _json_headers(**{"x-gitlab-token": "anything",
                               "x-gitlab-event": "Push Hook",
                               "x-gitlab-event-uuid": "gl-no-secret"})
    assert client.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                       headers=headers).status_code == 503
    assert delivered == []


# ---------------------------------------------------------------------------
# Linear
# ---------------------------------------------------------------------------


def test_linear_hmac_freshness_and_delivery(monkeypatch, tmp_path) -> None:
    client, delivered = _client(monkeypatch, tmp_path, _registry())
    body = json.dumps({"action": "update", "data": {"id": "ISSUE-1"}}).encode()
    headers = _json_headers(**{
        "linear-signature": hmac_sha256_hex("lin-secret", body),
        "linear-delivery": "lin-1",
        "linear-event": "Issue",
        "linear-timestamp": str(int(NOW)),
    })
    accepted = client.post(router_module.LINEAR_WEBHOOK_PATH, content=body, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert delivered[0].provider == "linear"

    stale = client.post(router_module.LINEAR_WEBHOOK_PATH, content=body,
                        headers={**headers, "linear-delivery": "lin-2",
                                 "linear-timestamp": str(int(NOW - 3600))})
    assert stale.status_code == 401

    bad_sig = client.post(router_module.LINEAR_WEBHOOK_PATH, content=body,
                          headers={**headers, "linear-delivery": "lin-3",
                                   "linear-signature": "0" * 64})
    assert bad_sig.status_code == 401
    assert len(delivered) == 1


# ---------------------------------------------------------------------------
# Generic HMAC V2
# ---------------------------------------------------------------------------


def _generic_headers(timestamp: float, body: bytes, secret: str = "gen-secret",
                     signature: str | None = None, delivery: str = "gen-1") -> dict[str, str]:
    if signature is None:
        digest = hmac.new(secret.encode(), f"{int(timestamp)}.".encode() + body,
                          hashlib.sha256).hexdigest()
        signature = f"sha256={digest}"
    return _json_headers(**{
        "x-atlas-timestamp": str(int(timestamp)),
        "x-atlas-signature-256": signature,
        "x-atlas-delivery": delivery,
        "x-atlas-event": "entity.updated",
    })


def test_generic_v2_accepts_fresh_and_rejects_replays(monkeypatch, tmp_path) -> None:
    client, delivered = _client(monkeypatch, tmp_path, _registry())
    body = json.dumps({"id": 7, "state": "open"}).encode()
    headers = _generic_headers(NOW, body)
    accepted = client.post(router_module.GENERIC_WEBHOOK_PATH, content=body, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert delivered[0].provider == "generic" and delivered[0].delivery_id == "gen-1"

    replay = client.post(router_module.GENERIC_WEBHOOK_PATH, content=body, headers=headers)
    assert replay.status_code == 202 and replay.json()["status"] == "duplicate"
    assert len(delivered) == 1

    stale = client.post(router_module.GENERIC_WEBHOOK_PATH, content=body,
                        headers=_generic_headers(NOW - 3600, body, delivery="gen-2"))
    assert stale.status_code == 401


def test_generic_rejects_v1_body_only_and_missing_timestamp(monkeypatch, tmp_path) -> None:
    client, delivered = _client(monkeypatch, tmp_path, _registry())
    body = b'{"id": 8}'
    v1 = "sha256=" + hmac.new(b"gen-secret", body, hashlib.sha256).hexdigest()
    missing_timestamp = _generic_headers(NOW, body, signature=v1)
    missing_timestamp.pop("x-atlas-timestamp")
    response = client.post(router_module.GENERIC_WEBHOOK_PATH, content=body,
                           headers=missing_timestamp)
    assert response.status_code == 401
    assert "V1" in response.json()["detail"]

    v1_with_timestamp = client.post(
        router_module.GENERIC_WEBHOOK_PATH, content=body,
        headers=_generic_headers(NOW, body, signature=v1, delivery="gen-v1"))
    assert v1_with_timestamp.status_code == 401
    assert "V1" in v1_with_timestamp.json()["detail"]
    assert delivered == []


# ---------------------------------------------------------------------------
# Rate limiting (before the body is read)
# ---------------------------------------------------------------------------


def test_generic_route_rate_limits_the_61st_request(monkeypatch, tmp_path) -> None:
    client, delivered = _client(monkeypatch, tmp_path, _registry())
    limiter = router_module.SlidingWindowRateLimiter(
        limit=60, window_seconds=60.0, clock=lambda: NOW)
    router_module.set_webhook_rate_limiter(limiter)
    try:
        body = b'{"id": 1}'
        for index in range(60):
            response = client.post(
                router_module.GENERIC_WEBHOOK_PATH,
                content=body,
                headers=_generic_headers(NOW, body, delivery=f"gen-rate-{index}"))
            assert response.status_code == 202, (index, response.text)
        blocked = client.post(
            router_module.GENERIC_WEBHOOK_PATH,
            content=body,
            headers=_generic_headers(NOW, body, delivery="gen-rate-60"))
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
        assert len(delivered) == 60
    finally:
        router_module.set_webhook_rate_limiter(None)


# ---------------------------------------------------------------------------
# Environment registry + generic-channel delivery dedup
# ---------------------------------------------------------------------------


def test_providers_from_env_registers_every_provider(monkeypatch) -> None:
    from atlas.webhooks.providers import providers_from_env

    monkeypatch.setenv("ATLAS_GITLAB_WEBHOOK_SECRET", "env-gitlab")
    monkeypatch.delenv("ATLAS_LINEAR_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("ATLAS_GENERIC_WEBHOOK_SECRET", raising=False)
    registry = providers_from_env(clock=CLOCK)
    assert registry.names() == ["generic", "github", "gitlab", "linear"]
    body = b'{"object_kind": "push"}'
    headers = _json_headers(**{
        "x-gitlab-token": "env-gitlab",
        "x-gitlab-event": "Push Hook",
        "x-gitlab-event-uuid": "env-1",
    })
    delivery = registry.resolve("gitlab").verify(headers, body)
    assert delivery.delivery_id == "env-1"
    from atlas.webhooks import WebhookSecretUnavailable

    with pytest.raises(WebhookSecretUnavailable):
        registry.resolve("linear").verify(
            _json_headers(**{"linear-signature": "0" * 64,
                             "linear-delivery": "l-1",
                             "linear-event": "Issue"}),
            body,
        )


def test_webhook_delivery_deduplicator_blocks_replays(tmp_path) -> None:
    from atlas.channels.adapters.webhook import DeliveryDeduplicator

    memory = DeliveryDeduplicator()
    assert memory.claim("webhook", "d-1") is True
    assert memory.claim("webhook", "d-1") is False
    assert memory.claim("webhook", "") is False

    store = DeliveryStore(tmp_path / "dedup.sqlite3", max_records=10, ttl_seconds=3600)
    backed = DeliveryDeduplicator(store=store)
    assert backed.claim("webhook", "d-1") is True
    assert backed.claim("webhook", "d-1") is False


# ---------------------------------------------------------------------------
# Ingress middleware covers every provider path
# ---------------------------------------------------------------------------


def test_ingress_middleware_bypasses_origin_guard_for_new_paths(monkeypatch, tmp_path) -> None:
    from atlas.origin_guard import OriginGuard

    stored, _delivered = _client(monkeypatch, tmp_path, _registry())
    del stored
    body = json.dumps({"object_kind": "push"}).encode()
    headers = _json_headers(**{
        "x-gitlab-token": "gl-secret",
        "x-gitlab-event": "Push Hook",
        "x-gitlab-event-uuid": "gl-mw-1",
    })
    remote = ("198.51.100.4", 1234)

    bare = FastAPI()
    bare.include_router(router_module.router)
    bare.add_middleware(OriginGuard)
    with TestClient(bare, client=remote) as blocked:
        assert blocked.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                            headers=headers).status_code == 403

    app = FastAPI()
    app.include_router(router_module.router)
    app.add_middleware(OriginGuard)
    app.add_middleware(router_module.WebhookIngressMiddleware)
    with TestClient(app, client=remote) as client:
        assert client.post(router_module.GITLAB_WEBHOOK_PATH, content=body,
                           headers=headers).status_code == 202
        assert client.get(router_module.GITLAB_WEBHOOK_PATH).status_code == 403