"""Bot provider registration: Feishu/Lark QR app creation + Weixin QR login.

External OAuth endpoints are injected fakes; the real clients are only used when
a deployment configures them (otherwise the state is an explicit
``external_blocked``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import channel_router
from atlas.channels.bots import BotStore
from atlas.channels.registrations import (
    FEISHU_APP_CREATE_URL,
    LARK_APP_CREATE_URL,
    RegistrationError,
    RegistrationNotFoundError,
    RegistrationService,
    mask_secret,
    provider_spec,
    resolve_domain,
)


class MemoryCredentials:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get(self, name: str, field: str) -> str | None:
        return self.values.get((name, field))

    def set(self, name: str, field: str, value: str) -> None:
        self.values[(name, field)] = value

    def delete(self, name: str, field: str) -> None:
        self.values.pop((name, field), None)


class FakeFeishuClient:
    """Device flow: pending → scanned → success with app credentials."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.polls = 0

    def begin(self, domain: str) -> dict:
        self.calls.append(("begin", domain))
        return {
            "device_code": f"dev-{domain}",
            "verification_uri_complete": f"https://{domain}.example/scan?code=1",
            "interval": 1,
            "expires_in": 120,
        }

    def poll(self, device_code: str) -> dict:
        self.calls.append(("poll", device_code))
        self.polls += 1
        if self.polls == 1:
            return {"state": "pending"}
        if self.polls == 2:
            return {"state": "scanned"}
        return {
            "state": "success",
            "app_id": "cli_feishu_appid_123",
            "app_secret": "super-secret-app-token",
        }


class FakeWeixinClient:
    def __init__(self) -> None:
        self.polls = 0

    def begin(self) -> dict:
        return {
            "session_key": "wx-session-1",
            "qr": "weixin://qr/abc",
            "qr_url": "https://weixin.example/login/abc",
            "expires_in": 120,
            "interval": 1,
        }

    def poll(self, session_key: str) -> dict:
        self.polls += 1
        if self.polls == 1:
            return {"state": "pending"}
        if self.polls == 2:
            return {"state": "scanned"}
        return {"state": "success", "bot_token": "ilink-bot-token-xyz", "account": "wx-account-1"}


@pytest.fixture()
def service() -> RegistrationService:
    return RegistrationService(
        credentials=MemoryCredentials(),
        feishu_client=FakeFeishuClient(),
        weixin_client=FakeWeixinClient(),
        clock=lambda: 1_000_000.0,
    )


def test_provider_directory_has_independent_feishu_and_lark(monkeypatch) -> None:
    monkeypatch.delenv("ATLAS_FEISHU_REGISTRATION_ENDPOINT", raising=False)
    rows = {row["id"]: row for row in RegistrationService().provider_infos()}
    assert rows["feishu"]["registration"] == "feishu_app_qr"
    assert rows["lark"]["registration"] == "feishu_app_qr"
    assert rows["lark"]["domains"] == ["lark"]
    assert rows["weixin"]["registration"] == "weixin_qr"
    assert rows["feishu"]["external_blocked"] is True  # no registration endpoint configured
    assert rows["telegram"]["registration"] == "botfather_qr"
    assert rows["telegram"]["external_blocked"] is False
    assert rows["webhook"]["registration"] == "manual"


def test_feishu_registration_saves_credentials_and_never_returns_secret(
    service: RegistrationService,
) -> None:
    credentials = service._credentials  # type: ignore[attr-defined]
    begun = service.begin("feishu", domain="feishu")
    assert begun["state"] == "pending"
    assert begun["qr"].startswith("https://feishu.example/scan")
    session_id = begun["session_id"]

    assert service.poll(session_id)["state"] == "pending"
    assert service.poll(session_id)["state"] == "scanned"
    done = service.poll(session_id)
    assert done["state"] == "success"
    assert done["qr"] == ""
    assert done["credentials_saved"] == ["app_id", "app_secret"]
    assert done["masked_credentials"]["app_id"] == mask_secret("cli_feishu_appid_123")
    assert "super-secret" not in str(done)
    assert credentials.get("feishu", "app_id") == "cli_feishu_appid_123"
    assert credentials.get("feishu", "app_secret") == "super-secret-app-token"
    # Feishu registration must not populate the independent Lark namespace.
    assert credentials.get("lark", "app_secret") is None


def test_lark_registration_uses_lark_domain_and_namespace(service: RegistrationService) -> None:
    credentials = service._credentials  # type: ignore[attr-defined]
    begun = service.begin("lark")
    assert begun["domain"] == "lark"
    assert begun["qr"].startswith("https://lark.example/scan")
    session_id = begun["session_id"]
    service.poll(session_id)
    service.poll(session_id)
    done = service.poll(session_id)
    assert done["state"] == "success"
    assert credentials.get("lark", "app_id") == "cli_feishu_appid_123"
    assert credentials.get("feishu", "app_id") is None


def test_weixin_qr_login_saves_ilink_token_for_both_namespaces(
    service: RegistrationService,
) -> None:
    credentials = service._credentials  # type: ignore[attr-defined]
    begun = service.begin("weixin")
    assert begun["state"] == "pending"
    assert begun["qr"] == "weixin://qr/abc"
    session_id = begun["session_id"]
    assert service.poll(session_id)["state"] == "pending"
    assert service.poll(session_id)["state"] == "scanned"
    done = service.poll(session_id)
    assert done["state"] == "success"
    assert done["masked_credentials"]["bot_token"] == mask_secret("ilink-bot-token-xyz")
    assert "ilink-bot-token-xyz" not in str(done)
    assert credentials.get("weixin", "bot_token") == "ilink-bot-token-xyz"
    assert credentials.get("wechat_personal", "bot_token") == "ilink-bot-token-xyz"
    assert credentials.get("weixin", "account") == "wx-account-1"


def test_blocked_provider_still_returns_a_usable_scan_link(monkeypatch) -> None:
    monkeypatch.delenv("ATLAS_FEISHU_REGISTRATION_ENDPOINT", raising=False)
    service = RegistrationService(credentials=MemoryCredentials())
    feishu = service.begin("feishu")
    assert feishu["state"] == "external_blocked"
    assert feishu["external_blocked"] is True
    assert feishu["qr"] == FEISHU_APP_CREATE_URL
    assert "外部阻塞" in feishu["error"]
    lark = service.begin("lark")
    assert lark["qr"] == LARK_APP_CREATE_URL
    weixin = service.begin("weixin")
    assert weixin["state"] == "external_blocked"
    assert weixin["qr"] == ""


def test_registration_state_machine_expiry_access_denied_and_cancel() -> None:
    now = [100.0]
    service = RegistrationService(
        credentials=MemoryCredentials(), feishu_client=FakeFeishuClient(),
        clock=lambda: now[0], ttl_seconds=30,
    )
    begun = service.begin("feishu")
    now[0] += 121  # the provider's expires_in (120) wins over the service default
    assert service.poll(begun["session_id"])["state"] == "expired"

    class DeniedClient(FakeFeishuClient):
        def poll(self, device_code: str) -> dict:
            return {"state": "access_denied", "error": "user rejected"}

    denied = RegistrationService(
        credentials=MemoryCredentials(), feishu_client=DeniedClient(),
    )
    session = denied.begin("feishu")
    result = denied.poll(session["session_id"])
    assert result["state"] == "access_denied"
    assert result["error"] == "user rejected"

    cancelled = service.cancel(service.begin("feishu")["session_id"])
    assert cancelled["state"] == "cancelled"
    # Cancelling a terminal session leaves its outcome untouched.
    assert service.cancel(begun["session_id"])["state"] == "expired"
    with pytest.raises(RegistrationNotFoundError):
        service.poll("reg-missing")
    with pytest.raises(RegistrationError):
        service.begin("discord")


def test_domain_and_spec_validation() -> None:
    assert resolve_domain("feishu") == "feishu"
    assert resolve_domain("lark") == "lark"
    with pytest.raises(RegistrationError):
        resolve_domain("feishu", "lark")  # independent providers: no cross-tenant app creation
    with pytest.raises(RegistrationError):
        resolve_domain("lark", "feishu")
    with pytest.raises(RegistrationError):
        resolve_domain("feishu", "wecom")
    with pytest.raises(RegistrationError):
        provider_spec("nope")
    assert mask_secret("short") == "••••"
    assert mask_secret("") == ""


@pytest.fixture()
def api_client(service: RegistrationService, tmp_path: Path):
    channel_router.set_registration_service(service)
    channel_router.set_bot_store(BotStore(tmp_path / "bots.sqlite"))
    app = FastAPI()
    app.include_router(channel_router.router)
    with TestClient(app) as client:
        yield client
    channel_router.set_registration_service(None)
    channel_router.set_bot_store(None)


def test_successful_feishu_registration_enables_registered_channel(
    service: RegistrationService, tmp_path: Path,
) -> None:
    from atlas.channels import ChannelManager
    from atlas.channels.adapters.feishu import FeishuAdapter, LarkAdapter

    manager = ChannelManager(
        db_path=tmp_path / "channels.db",
        config_path=tmp_path / "channels.json",
        credentials=service._credentials,  # type: ignore[attr-defined]
    )
    manager.register_channel("feishu", FeishuAdapter)
    manager.register_channel("lark", LarkAdapter)
    channel_router.set_channel_manager(manager)
    channel_router.set_registration_service(service)
    app = FastAPI()
    app.include_router(channel_router.router)
    try:
        with TestClient(app) as client:
            session = client.post(
                "/api/channels/bot-providers/feishu/registration", json={},
            ).json()["registration"]
            body = session
            for _ in range(3):
                body = client.get(
                    f"/api/channels/bot-providers/registration/{session['session_id']}",
                ).json()["registration"]
            assert body["state"] == "success"
            assert body["activation"]["enabled"] is True
            assert body["activation"]["target"] == "feishu"
            assert manager.configs["feishu"]["enabled"] is True
            assert manager.configs.get("lark") is None  # independent provider untouched
    finally:
        channel_router.set_channel_manager(None)
        channel_router.set_registration_service(None)


def test_provider_catalog_and_registration_api(api_client: TestClient) -> None:
    catalog = api_client.get("/api/channels/bot-providers")
    assert catalog.status_code == 200
    rows = {row["id"]: row for row in catalog.json()["providers"]}
    assert rows["lark"]["registered"] is False  # no manager registered on the bare app
    assert rows["feishu"]["capabilities"]["streaming_cards"] is True
    assert "lark" in rows["feishu"]["capabilities"]["domains"]
    assert rows["telegram"]["capabilities"]["streaming"] == "edit_message"
    assert rows["feishu"]["external_blocked"] is False

    begun = api_client.post(
        "/api/channels/bot-providers/feishu/registration", json={"domain": "feishu"},
    )
    assert begun.status_code == 200
    registration = begun.json()["registration"]
    assert registration["state"] == "pending"
    session_id = registration["session_id"]

    assert api_client.get(
        f"/api/channels/bot-providers/registration/{session_id}",
    ).json()["registration"]["state"] == "pending"
    api_client.get(f"/api/channels/bot-providers/registration/{session_id}")
    done = api_client.get(f"/api/channels/bot-providers/registration/{session_id}")
    assert done.json()["registration"]["state"] == "success"

    health = api_client.get("/api/channels/bot-providers/feishu/health")
    assert health.status_code == 200
    assert health.json()["provider"] == "feishu"
    assert health.json()["bot_count"] == 0

    missing = api_client.get("/api/channels/bot-providers/nope/health")
    assert missing.status_code == 404
    assert api_client.post(
        "/api/channels/bot-providers/nope/registration", json={},
    ).status_code == 422
