"""Bot provider registration (ZCode ``bots.setup`` / QR registration parity).

ZCode registers a bot by scanning a QR code instead of asking the operator to
copy secrets out of a provider console:

* **Feishu / Lark** — "扫码创建应用" starts an app-registration device flow;
  the poll returns ``app_id`` / ``app_secret`` and ZCode stores them.
* **Weixin (iLink)** — "微信扫码登录" starts a login session; the poll returns
  the iLink ``bot_token`` and the operator must send one message to activate
  the conversation.
* **Telegram** — the QR only opens @BotFather; the token is still pasted (or
  captured from the BotFather deep link).
* **Webhook** — manual shared-secret setup.

The provider calls themselves are external OAuth flows: this module defines the
injected client protocols and a :class:`RegistrationService` state machine so
the UI and the whole credential-save path are exercised with fake providers in
tests.  A deployment without the external endpoint reports an explicit
``external_blocked`` state instead of pretending the QR works.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from atlas.channels.credentials import channel_credentials

#: States the registration UI understands (ZCode i18n parity).
REGISTRATION_STATES = frozenset({
    "pending", "scanned", "success", "expired", "access_denied",
    "error", "manual", "external_blocked", "cancelled",
})
TERMINAL_STATES = frozenset({
    "success", "expired", "access_denied", "error", "external_blocked", "cancelled",
})
SECRET_FIELDS = frozenset({"app_secret", "bot_token", "secret", "token"})
_SESSION_ID_RE = re.compile(r"^reg-[a-f0-9]{12}$")
_PROVIDER_RE = re.compile(r"^[a-z0-9_-]{1,40}$")

FEISHU_DOMAIN = "feishu"
LARK_DOMAIN = "lark"
FEISHU_APP_CREATE_URL = "https://open.feishu.cn/app"
LARK_APP_CREATE_URL = "https://open.larksuite.com/app"

#: Static provider directory surfaced by ``GET /api/channels/bot-providers``.
PROVIDER_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "telegram", "label": "Telegram", "registration": "botfather_qr",
        "description": "创建机器人，再消息绑定。",
        "setup": (
            "在 Telegram 中打开 @BotFather 创建 bot 并粘贴 HTTP API Token；"
            "随后在私聊发送 /bind <code>。"
        ),
        "docs": "https://core.telegram.org/bots", "domains": [],
    },
    {
        "id": "feishu", "label": "飞书", "registration": "feishu_app_qr",
        "description": "扫码创建应用，再消息绑定。",
        "setup": "用飞书扫码创建自建应用；未配置注册端点时可手动创建应用并填写 App ID/Secret。",
        "docs": "https://open.feishu.cn/document/", "domains": [FEISHU_DOMAIN],
    },
    {
        "id": "lark", "label": "Lark", "registration": "feishu_app_qr",
        "description": "扫码创建应用，再消息绑定。",
        "setup": "用 Lark 扫码创建自建应用；未配置注册端点时可手动创建应用并填写 App ID/Secret。",
        "docs": "https://open.larksuite.com/document/", "domains": [LARK_DOMAIN],
    },
    {
        "id": "weixin", "label": "微信", "registration": "weixin_qr",
        "description": "扫码登录，首条消息激活。",
        "setup": "用微信扫码完成 iLink 登录；扫码后向 Bot 发送任意消息激活会话。",
        "docs": "https://developers.weixin.qq.com/doc/offiaccount/", "domains": [],
    },
    {
        "id": "webhook", "label": "Webhook", "registration": "manual",
        "description": "从你的系统接收入站回调，并可配置出站回复。",
        "setup": (
            "约定共享 secret；外部系统向 /api/channels/webhook/inbound "
            "发送 text=/bind <code>。"
        ),
        "docs": "https://www.rfc-editor.org/rfc/rfc2104", "domains": [],
    },
)


class RegistrationError(ValueError):
    """Invalid provider/domain/session request."""


class RegistrationNotFoundError(LookupError):
    """No registration session with the requested id."""


class FeishuRegistrationClient(Protocol):
    """External Feishu/Lark app-registration device flow."""

    def begin(self, domain: str) -> dict[str, Any]: ...

    def poll(self, device_code: str) -> dict[str, Any]: ...


class WeixinRegistrationClient(Protocol):
    """External Weixin iLink QR login flow."""

    def begin(self) -> dict[str, Any]: ...

    def poll(self, session_key: str) -> dict[str, Any]: ...


def provider_spec(provider: str) -> dict[str, Any]:
    wanted = str(provider or "").strip().lower()
    for spec in PROVIDER_SPECS:
        if spec["id"] == wanted:
            return dict(spec)
    raise RegistrationError(f"未知 bot provider: {provider}")


def resolve_domain(provider: str, domain: str = "") -> str:
    """Provider → tenant domain.  ``lark`` is always the Lark tenant."""
    spec = provider_spec(provider)
    requested = str(domain or "").strip().lower()
    if provider == LARK_DOMAIN:
        if requested and requested != LARK_DOMAIN:
            raise RegistrationError("lark 注册只支持 Lark 域名")
        return LARK_DOMAIN
    if requested and requested not in (spec.get("domains") or []):
        raise RegistrationError(f"{provider} 不支持域名 {requested}")
    return requested or (spec.get("domains") or [""])[0]


def mask_secret(value: str) -> str:
    """Never return a provider secret: keep only a recognisable prefix."""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "••••"
    return f"{text[:4]}…{text[-2:]}"


@dataclass
class RegistrationSession:
    session_id: str
    provider: str
    domain: str
    state: str
    qr: str = ""
    qr_url: str = ""
    hint: str = ""
    error: str = ""
    external_blocked: bool = False
    expires_at: float = 0.0
    created_at: float = 0.0
    updated_at: float = 0.0
    bot_id: str = ""
    device_code: str = ""
    poll_interval: float = 2.0
    credentials_saved: list[str] = field(default_factory=list)
    masked_credentials: dict[str, str] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "provider": self.provider,
            "domain": self.domain,
            "state": self.state,
            "qr": self.qr,
            "qr_url": self.qr_url,
            "hint": self.hint,
            "error": self.error,
            "external_blocked": self.external_blocked,
            "expires_at": self.expires_at or None,
            "poll_interval": self.poll_interval,
            "bot_id": self.bot_id,
            "credentials_saved": list(self.credentials_saved),
            "masked_credentials": dict(self.masked_credentials),
        }


def _session_id() -> str:
    return f"reg-{uuid.uuid4().hex[:12]}"


def _normalize_state(value: Any) -> str:
    state = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "waiting": "pending", "wait": "pending", "authorization_pending": "pending",
        "confirmed": "success", "ok": "success", "done": "success",
        "denied": "access_denied", "authorization_denied": "access_denied",
        "timeout": "expired", "timeout_expired": "expired",
    }
    return aliases.get(state, state)


class RegistrationService:
    """In-memory registration sessions with credential persistence.

    ``feishu_client`` / ``weixin_client`` are injected; a deployment without
    them (or without the corresponding env endpoint) reports
    ``external_blocked``.  Tests inject fakes and assert the whole begin →
    poll → save-credential path.
    """

    def __init__(
        self,
        *,
        credentials: Any = None,
        feishu_client: Any = None,
        weixin_client: Any = None,
        clock: Any = None,
        ttl_seconds: float = 300.0,
    ) -> None:
        self._credentials = credentials or channel_credentials
        self._feishu_client = feishu_client
        self._weixin_client = weixin_client
        self._clock = clock or time.time
        self.ttl_seconds = max(30.0, float(ttl_seconds or 300.0))
        self._sessions: dict[str, RegistrationSession] = {}
        self._lock = threading.RLock()

    # -- provider directory -------------------------------------------------

    def external_blocked(self, provider: str) -> bool:
        spec = provider_spec(provider)
        kind = spec["registration"]
        if kind == "feishu_app_qr":
            return self._feishu_client is None and not _registration_endpoint()
        if kind == "weixin_qr":
            return self._weixin_client is None
        return False

    def provider_infos(self) -> list[dict[str, Any]]:
        rows = []
        for spec in PROVIDER_SPECS:
            row = dict(spec)
            row["external_blocked"] = self.external_blocked(str(spec["id"]))
            row["available"] = not row["external_blocked"] or spec["registration"] == "manual"
            row["session_ttl_seconds"] = self.ttl_seconds
            rows.append(row)
        return rows

    def provider_info(self, provider: str) -> dict[str, Any]:
        info = next(
            (row for row in self.provider_infos() if row["id"] == str(provider).strip().lower()),
            None,
        )
        if info is None:
            raise RegistrationError(f"未知 bot provider: {provider}")
        return info

    # -- begin / poll / cancel ---------------------------------------------

    def begin(
        self, provider: str, *, domain: str = "", bot_id: str = "", account: str = "",
    ) -> dict[str, Any]:
        spec = provider_spec(provider)
        provider = str(spec["id"])
        now = self._clock()
        session = RegistrationSession(
            session_id=_session_id(), provider=provider,
            domain=resolve_domain(provider, domain) if spec.get("domains") else "",
            state="pending", created_at=now, updated_at=now, bot_id=str(bot_id or ""),
        )
        kind = str(spec["registration"])
        if kind == "botfather_qr":
            session.state = "manual"
            session.qr = "https://t.me/BotFather"
            session.qr_url = session.qr
            session.hint = "扫码打开 @BotFather 创建机器人，然后粘贴 token。"
            session.expires_at = 0.0
            return self._store(session).public()
        if kind == "manual":
            session.state = "manual"
            session.hint = str(spec["setup"])
            session.expires_at = 0.0
            return self._store(session).public()
        if self.external_blocked(provider):
            session.state = "external_blocked"
            session.external_blocked = True
            session.expires_at = now + self.ttl_seconds
            if kind == "feishu_app_qr":
                session.qr = (
                    FEISHU_APP_CREATE_URL if session.domain == FEISHU_DOMAIN
                    else LARK_APP_CREATE_URL
                )
                session.qr_url = session.qr
                session.hint = (
                    "真实扫码创建应用需要飞书/Lark 开放平台 OAuth 端点；"
                    "可扫码打开开放平台手动创建应用。"
                )
                session.error = "外部阻塞：未配置飞书应用注册端点"
            else:
                session.hint = "真实微信扫码登录需要自备 iLink 兼容服务；当前未配置登录端点。"
                session.error = "外部阻塞：未配置微信 iLink 登录端点"
            return self._store(session).public()
        try:
            if kind == "feishu_app_qr":
                result = dict(self._feishu_client.begin(session.domain) or {})
                session.device_code = str(
                    result.get("device_code") or result.get("session_key") or "")
                session.poll_interval = _positive_float(result.get("interval"), 2.0)
                session.qr = str(result.get("qr") or result.get("verification_uri_complete")
                                 or result.get("verification_uri") or "")
                session.qr_url = str(result.get("verification_uri_complete")
                                     or result.get("verification_uri") or session.qr)
                session.hint = str(result.get("hint") or (
                    "用飞书扫码并确认创建应用。" if session.domain == FEISHU_DOMAIN
                    else "用 Lark 扫码并确认创建应用。"))
                if not session.device_code:
                    raise RegistrationError("注册端点未返回 device_code")
            else:
                result = dict(self._weixin_client.begin() or {})
                session.device_code = str(
                    result.get("session_key") or result.get("device_code") or "")
                session.poll_interval = _positive_float(result.get("interval"), 2.0)
                session.qr = str(result.get("qr") or "")
                session.qr_url = str(result.get("qr_url") or "")
                session.hint = str(result.get("hint") or "用微信扫码并确认登录。")
                if not session.device_code:
                    raise RegistrationError("iLink 登录端点未返回会话标识")
            session.state = _normalize_state(result.get("state")) or "pending"
            if session.state not in REGISTRATION_STATES:
                session.state = "pending"
            session.expires_at = now + _positive_float(result.get("expires_in"), self.ttl_seconds)
            if result.get("account"):
                session.masked_credentials["account"] = mask_secret(str(result["account"]))
            return self._store(session).public()
        except RegistrationError:
            raise
        except Exception as exc:  # noqa: BLE001 — provider failures are a UI state
            session.state = "error"
            session.error = f"启动扫码注册失败：{type(exc).__name__}: {str(exc)[:300]}"
            session.expires_at = now + self.ttl_seconds
            return self._store(session).public()

    def poll(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            raise RegistrationNotFoundError(session_id)
        now = self._clock()
        if session.state in TERMINAL_STATES:
            return session.public()
        if session.expires_at and now >= session.expires_at:
            session.state = "expired"
            session.updated_at = now
            return session.public()
        try:
            kind = str(provider_spec(session.provider)["registration"])
            if kind == "feishu_app_qr":
                result = dict(self._feishu_client.poll(session.device_code) or {})
            elif kind == "weixin_qr":
                result = dict(self._weixin_client.poll(session.device_code) or {})
            else:  # manual flows carry no poll endpoint
                return session.public()
            state = _normalize_state(result.get("state")) or "pending"
            if state not in REGISTRATION_STATES:
                state = "error"
                session.error = f"未知注册状态：{result.get('state')}"
            session.state = state
            session.updated_at = now
            if result.get("qr"):
                session.qr = str(result["qr"])
            if result.get("error"):
                session.error = str(result["error"])[:500]
            if state == "success":
                self._save_credentials(session, result)
                session.qr = ""
            return session.public()
        except Exception as exc:  # noqa: BLE001 — poll failures are recoverable states
            session.state = "error"
            session.error = f"扫码注册查询失败：{type(exc).__name__}: {str(exc)[:300]}"
            session.updated_at = now
            return session.public()

    def cancel(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            raise RegistrationNotFoundError(session_id)
        if session.state not in TERMINAL_STATES:
            session.state = "cancelled"
            session.qr = ""
            session.updated_at = self._clock()
        return session.public()

    def get(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            raise RegistrationNotFoundError(session_id)
        return session.public()

    def _store(self, session: RegistrationSession) -> RegistrationSession:
        with self._lock:
            self._sessions[session.session_id] = session
            # Keep the cache bounded; expired sessions are never polled again.
            if len(self._sessions) > 256:
                for key in sorted(self._sessions, key=lambda k: self._sessions[k].created_at)[:64]:
                    if self._sessions[key].state in TERMINAL_STATES:
                        self._sessions.pop(key, None)
        return session

    # -- credential persistence --------------------------------------------

    def _save_credentials(self, session: RegistrationSession, result: dict[str, Any]) -> None:
        provider = session.provider
        pairs: list[tuple[str, str, str]] = []  # (namespace, field, value)
        if provider in (FEISHU_DOMAIN, LARK_DOMAIN):
            for field_name in ("app_id", "app_secret", "verification_token", "encrypt_key"):
                value = str(result.get(field_name) or "")
                if value:
                    pairs.append((provider, field_name, value))
        elif provider == "weixin":
            token = str(result.get("bot_token") or result.get("token") or "")
            if token:
                # ZCode ``weixin`` is the iLink bot; the personal adapter and
                # the official-account adapter read the same provider namespace.
                pairs.append(("weixin", "bot_token", token))
                pairs.append(("wechat_personal", "bot_token", token))
            if result.get("account"):
                pairs.append(("weixin", "account", str(result["account"])))
        saved: list[str] = []
        for namespace, field_name, value in pairs:
            try:
                self._credentials.set(namespace, field_name, value)
            except Exception as exc:  # noqa: BLE001 — report storage failure, never fake success
                session.state = "error"
                session.error = f"凭据保存失败：{type(exc).__name__}: {str(exc)[:300]}"
                return
            saved.append(field_name)
            session.masked_credentials[field_name] = mask_secret(value)
        session.credentials_saved = saved
        session.bot_id = session.bot_id or str(result.get("bot_id") or "")


def _positive_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    return parsed if parsed > 0 else float(default)


def _registration_endpoint() -> str:
    return str(os.environ.get("ATLAS_FEISHU_REGISTRATION_ENDPOINT") or "").strip()


class HttpFeishuRegistrationClient:
    """Real Feishu/Lark app-registration device flow over the configured endpoint.

    The endpoint is an external service (ZCode ships a hosted registration
    broker).  ``begin``/``poll`` are thin HTTP calls so a deployment can point
    ``ATLAS_FEISHU_REGISTRATION_ENDPOINT`` at its broker without code changes.
    """

    def __init__(self, endpoint: str = "", *, timeout: float = 15.0, transport: Any = None) -> None:
        self.endpoint = (endpoint or _registration_endpoint()).rstrip("/")
        if not self.endpoint:
            raise RegistrationError("未配置 ATLAS_FEISHU_REGISTRATION_ENDPOINT")
        self.timeout = timeout
        self._transport = transport

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx

        with httpx.Client(timeout=self.timeout) as client:
            response = client.post(f"{self.endpoint}{path}", json=payload)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise RegistrationError("注册端点返回格式无效")
        return data

    def begin(self, domain: str) -> dict[str, Any]:
        return self._post("/v1/app-registration/begin", {"domain": domain})

    def poll(self, device_code: str) -> dict[str, Any]:
        return self._post("/v1/app-registration/poll", {"device_code": device_code})


__all__ = [
    "FEISHU_APP_CREATE_URL",
    "FEISHU_DOMAIN",
    "HttpFeishuRegistrationClient",
    "LARK_APP_CREATE_URL",
    "LARK_DOMAIN",
    "PROVIDER_SPECS",
    "REGISTRATION_STATES",
    "RegistrationError",
    "RegistrationNotFoundError",
    "RegistrationService",
    "RegistrationSession",
    "TERMINAL_STATES",
    "mask_secret",
    "provider_spec",
    "resolve_domain",
]
