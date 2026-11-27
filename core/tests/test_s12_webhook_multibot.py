"""Session 12 acceptance for independently signed webhook bot identities."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import webhook_router
from atlas.webhooks import DeliveryStore
from atlas.webhooks.providers import GenericHmacV2Provider, ProviderRegistry


def _client(monkeypatch, tmp_path):
    delivered = []
    registry = ProviderRegistry([GenericHmacV2Provider(secret="shared-secret", clock=lambda: 1_700_000_000)])
    store = DeliveryStore(tmp_path / "deliveries.sqlite3")

    async def dispatch(delivery):
        delivered.append(delivery)
        return {"matched": 1, "fired": [], "errors": []}

    monkeypatch.setattr(webhook_router, "get_webhook_registry", lambda: registry)
    monkeypatch.setattr(webhook_router, "get_webhook_delivery_store", lambda: store)
    monkeypatch.setattr(webhook_router, "get_webhook_dispatcher", lambda: dispatch)
    webhook_router._BOT_HEALTH.clear()
    app = FastAPI()
    app.include_router(webhook_router.router)
    return TestClient(app), delivered


def _headers(secret: str, delivery_id: str, body: bytes):
    timestamp = "1700000000"
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {
        "content-type": "application/json",
        "x-atlas-timestamp": timestamp,
        "x-atlas-signature-256": f"sha256={signature}",
        "x-atlas-delivery": delivery_id,
        "x-atlas-event": "issue.updated",
    }


@pytest.mark.unit
def test_multibot_route_uses_bot_secret_and_routes_bot_identity(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_GENERIC_BOT_ALPHA_WEBHOOK_SECRET", "alpha-secret")
    monkeypatch.setenv("ATLAS_GENERIC_BOT_BETA_WEBHOOK_SECRET", "beta-secret")
    client, delivered = _client(monkeypatch, tmp_path)
    body = json.dumps({"action": "updated"}).encode()
    url = "/api/webhooks/generic/bots/alpha"

    rejected = client.post(url, content=body, headers=_headers("beta-secret", "alpha-1", body))
    assert rejected.status_code == 401
    accepted = client.post(url, content=body, headers=_headers("alpha-secret", "alpha-1", body))
    assert accepted.status_code == 202, accepted.text
    assert delivered[0].provider == "generic:alpha"
    assert delivered[0].payload["bot_id"] == "alpha"

    status = client.get("/api/webhooks/bots/status")
    assert status.status_code == 200
    assert status.json()["bots"]["generic/alpha"]["accepted"] == 1
    assert status.json()["bots"]["generic/alpha"]["failed"] == 1


@pytest.mark.unit
def test_multibot_deduplicates_per_bot_and_requires_configured_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_GENERIC_BOT_ALPHA_WEBHOOK_SECRET", "alpha-secret")
    monkeypatch.setenv("ATLAS_GENERIC_BOT_BETA_WEBHOOK_SECRET", "beta-secret")
    client, delivered = _client(monkeypatch, tmp_path)
    body = b'{"id":1}'
    response = client.post("/api/webhooks/generic/bots/alpha", content=body, headers=_headers("alpha-secret", "same-id", body))
    replay = client.post("/api/webhooks/generic/bots/alpha", content=body, headers=_headers("alpha-secret", "same-id", body))
    other_bot = client.post("/api/webhooks/generic/bots/beta", content=body, headers=_headers("beta-secret", "same-id", body))
    assert response.status_code == other_bot.status_code == 202
    assert replay.json()["status"] == "duplicate"
    assert len(delivered) == 2

    missing = client.post("/api/webhooks/generic/bots/not-configured", content=body, headers=_headers("whatever", "new-id", body))
    assert missing.status_code == 503
