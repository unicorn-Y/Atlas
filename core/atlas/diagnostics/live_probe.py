"""Opt-in, bounded, read-only provider probes for Atlas diagnostics (HPACK-30).

Port of the safety contract of the reference ``hermes doctor --live`` module:

* **Opt-in only.** With ``live=False`` (the default) this module performs *zero*
  network I/O and returns an empty list — probe targets are not even resolved.
* **Read-only.** Every probe is one metadata ``GET``; this module contains no
  POST/PUT/DELETE code path.
* **Bounded.** One monotonic deadline caps the whole batch (default 15 s) and
  each probe has its own timeout (default 5 s, truncated by the remaining
  deadline). A probe that cannot start before the deadline is reported as
  ``skip/skipped``; a probe that exhausts its slice is ``fail/timeout``.
* **No redirects.** A 3xx response is never followed: the probe reports
  ``warn/reachable`` so a diagnostics command cannot be bounced to another host.
* **No secret leakage.** Credentials come from an environment variable or an
  injected secret only, and ``detail`` names the variable, never its value.
* **No self-repair.** This module never writes configuration; probing observes,
  it does not repair.

Tests exercise it against a real loopback ``http.server``; the ``transport``
parameter exists solely so pure classification logic can be unit-tested without
a socket.
"""

from __future__ import annotations

import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TOTAL_DEADLINE_S = 15.0
DEFAULT_PROBE_TIMEOUT_S = 5.0

PASS = "pass"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

REACHABLE = "reachable"
AUTH = "auth"
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
SKIPPED = "skipped"
INVALID = "invalid"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})

_MAX_DETAIL_CHARS = 500
_MIN_PROBE_TIMEOUT_S = 0.05
_VERSION_SEGMENT = re.compile(r"v\d+[a-z0-9]*", re.IGNORECASE)

_Transport = Callable[..., int]
_Now = Callable[[], float]


@dataclass
class ProbeResult:
    """Outcome of one opt-in probe.

    ``status`` is one of ``pass|warn|fail|skip``; ``category`` explains why and
    is one of ``reachable|auth|timeout|unreachable|skipped|invalid``.
    """

    name: str
    status: str
    category: str
    detail: str = ""
    duration_ms: int = 0
    http_status: int | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a plain, JSON-ready copy (never contains a credential)."""
        return {
            "name": self.name,
            "status": self.status,
            "category": self.category,
            "detail": self.detail,
            "duration_ms": int(self.duration_ms),
            "http_status": self.http_status,
        }


@dataclass(frozen=True)
class ProbeSpec:
    """One probe target resolved from config; carries an env *name*, never a value."""

    name: str
    url: str
    api_key_env: str = ""
    header: str = "Authorization"
    scheme: str = "Bearer"


def classify_status_code(code: int | None) -> tuple[str, str]:
    """Map an HTTP status code onto ``(status, category)``. Pure; no I/O.

    - ``2xx`` → ``pass/reachable``
    - ``401``/``403`` → ``fail/auth``
    - ``408``/``504`` → ``fail/timeout``
    - other ``3xx`` → ``warn/reachable`` (server answered; redirect not followed)
    - other ``4xx``/``5xx`` → ``warn/reachable`` (endpoint answered but unhealthy)
    - missing or out-of-range values → ``fail/invalid``
    """
    if isinstance(code, bool) or not isinstance(code, int) or not 100 <= code <= 599:
        return (FAIL, INVALID)
    if code < 200:  # informational: never a final metadata answer
        return (FAIL, INVALID)
    if 200 <= code < 300:
        return (PASS, REACHABLE)
    if code in (401, 403):
        return (FAIL, AUTH)
    if code in (408, 504):
        return (FAIL, TIMEOUT)
    return (WARN, REACHABLE)


def probe_endpoint(
    name: str,
    url: str,
    *,
    api_key_env: str = "",
    header: str = "Authorization",
    scheme: str = "Bearer",
    secret: str | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    deadline: float | None = None,
    transport: _Transport | None = None,
    now: _Now = time.monotonic,
) -> ProbeResult:
    """Probe one read-only metadata endpoint and classify the outcome.

    ``url`` must be absolute ``http``/``https``; anything else is
    ``fail/invalid`` without a request. An empty URL or a missing credential is
    ``skip/skipped`` without a request. ``deadline`` is an absolute
    ``time.monotonic()`` timestamp; a probe with no time slice left is skipped
    before it starts. ``secret`` overrides the environment lookup and is used
    only for the request header — it is never echoed in ``detail``.
    """
    started = now()

    def _elapsed_ms() -> int:
        return max(0, int(round((now() - started) * 1000)))

    def _result(
        status: str, category: str, detail: str, http_status: int | None = None,
    ) -> ProbeResult:
        return ProbeResult(name, status, category, _clip(detail), _elapsed_ms(), http_status)

    clean_url = str(url or "").strip()
    if not clean_url:
        return _result(SKIP, SKIPPED, "未配置 URL；跳过（未发起请求）")
    problem = _url_problem(clean_url)
    if problem:
        return _result(FAIL, INVALID, f"URL 不可用（{problem}）；未发起请求")

    env_hint = str(api_key_env or "").strip()
    key = str(secret or "").strip()
    if not key:
        if not env_hint:
            return _result(SKIP, SKIPPED, "未提供凭据环境变量；跳过（未发起请求）")
        key = os.environ.get(env_hint, "").strip()
        if not key:
            return _result(SKIP, SKIPPED, f"未配置 {env_hint}；跳过（未发起请求）")

    effective_timeout = max(_MIN_PROBE_TIMEOUT_S, float(timeout_s))
    if deadline is not None:
        remaining = deadline - started
        if remaining <= _MIN_PROBE_TIMEOUT_S:
            return _result(SKIP, SKIPPED, "总 deadline 已耗尽；跳过（未发起请求）")
        effective_timeout = min(effective_timeout, remaining)

    headers = {
        "Accept": "application/json",
        "User-Agent": "atlas-doctor-live/1.0",
    }
    if key:
        headers[str(header or "Authorization")] = (
            f"{scheme} {key}" if str(scheme or "").strip() else key
        )

    status_code: int | None
    try:
        if transport is not None:
            status_code = int(transport(clean_url, headers=headers, timeout=effective_timeout))
        else:
            status_code = _http_get_status(clean_url, headers, effective_timeout)
    except TimeoutError:
        return _result(FAIL, TIMEOUT, f"请求超时（>{effective_timeout:.2f}s）；检查网络或代理")
    except urllib.error.HTTPError as exc:  # subclass of URLError: must come first
        status_code = int(exc.code)
        exc.close()  # HTTPError owns a response file object; release it
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return _result(FAIL, TIMEOUT, f"请求超时（>{effective_timeout:.2f}s）；检查网络或代理")
        return _result(FAIL, UNREACHABLE, f"连接失败：{_reason_text(exc.reason)}")
    except OSError as exc:
        return _result(FAIL, UNREACHABLE, f"连接失败：{type(exc).__name__}")
    except Exception as exc:  # noqa: BLE001 - one probe must never kill the batch
        return _result(FAIL, UNREACHABLE, f"探针异常：{type(exc).__name__}")

    if status_code is None:
        return _result(FAIL, INVALID, "未取得 HTTP 状态")
    status, category = classify_status_code(status_code)
    if category == AUTH:
        target = env_hint or "注入的凭据"
        detail = f"鉴权失败（HTTP {status_code}）；请检查 {target}"
    elif status == PASS:
        detail = f"HTTP {status_code}；端点可达"
    elif category == TIMEOUT:
        detail = f"HTTP {status_code}；服务端报告超时"
    elif 300 <= status_code < 400:
        detail = f"HTTP {status_code}；服务器返回重定向，按策略不跟随"
    else:
        detail = f"HTTP {status_code}；端点可达但响应异常"
    return _result(status, category, detail, status_code)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse to follow redirects: a diagnostics probe must not be bounced away."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener_for(url: str) -> urllib.request.OpenerDirector:
    host = (urlsplit(url).hostname or "").lower()
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if host in LOOPBACK_HOSTS:
        # Never proxy loopback: an operator proxy would answer for the local
        # endpoint and turn a real connectivity result into a fabricated one.
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _http_get_status(url: str, headers: dict[str, str], timeout: float) -> int:
    """One GET at the single HTTP seam; raises urllib/socket errors unchanged."""
    request = urllib.request.Request(url, headers=headers, method="GET")
    with _opener_for(url).open(request, timeout=timeout) as response:
        return int(response.status)


def _url_problem(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "无法解析"
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return f"协议必须是 http/https，实际为 {scheme or '空'}"
    if not parts.hostname:
        return "缺少主机名"
    return ""


def _reason_text(reason: Any) -> str:
    text = str(reason) or type(reason).__name__
    return " ".join(text.split())[:200]


def _clip(detail: str) -> str:
    return " ".join(str(detail or "").split())[:_MAX_DETAIL_CHARS]


def _metadata_url(base_url: str) -> str:
    """Read-only metadata URL for an OpenAI-compatible base URL (``GET .../models``)."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    try:
        path = urlsplit(base).path
    except ValueError:
        return ""
    last = path.rsplit("/", 1)[-1] if path else ""
    if _VERSION_SEGMENT.fullmatch(last):
        return f"{base}/models"
    return f"{base}/v1/models"


def _config_value(config: Any, dotted: str, default: Any = None) -> Any:
    """Read one dotted config value from an ``AtlasConfig``-like object or a plain dict."""
    if config is None:
        return default
    if isinstance(config, Mapping):
        node: Any = config
        for key in dotted.split("."):
            if not isinstance(node, Mapping) or key not in node:
                return default
            node = node[key]
        return node
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(dotted, default)
        except TypeError:
            return getter(dotted) or default
    return default


def probe_specs_from_config(config: Any) -> list[ProbeSpec]:
    """Resolve probe targets from config. Reads no secret value and writes nothing.

    Sources, in order: an explicit ``diagnostics.live_probes`` list, the
    configured gateway (``models.gateway.base_url``), then each
    ``models.custom`` entry that declares a ``base_url``. Duplicate
    ``(name, url)`` pairs are dropped.
    """
    specs: list[ProbeSpec] = []
    explicit = _config_value(config, "diagnostics.live_probes", [])
    if isinstance(explicit, list):
        for index, entry in enumerate(explicit):
            if not isinstance(entry, Mapping):
                continue
            fallback = f"probe{index + 1}"
            name = str(entry.get("name") or fallback).strip() or fallback
            specs.append(ProbeSpec(
                name=name[:120],
                url=str(entry.get("url") or ""),
                api_key_env=str(entry.get("api_key_env") or ""),
                header=str(entry.get("header") or "Authorization"),
                scheme=str(entry.get("scheme") or "Bearer"),
            ))

    gateway_raw = str(_config_value(config, "models.gateway.base_url", "") or "")
    gateway_url = _metadata_url(gateway_raw)
    if gateway_url:
        specs.append(ProbeSpec("gateway", gateway_url, "ATLAS_API_KEY"))

    custom = _config_value(config, "models.custom", [])
    if isinstance(custom, list):
        for entry in custom:
            if not isinstance(entry, Mapping):
                continue
            url = _metadata_url(str(entry.get("base_url") or ""))
            if not url:
                continue
            identifier = str(entry.get("id") or entry.get("name") or "custom").strip() or "custom"
            specs.append(ProbeSpec(
                name=f"model:{identifier}"[:120],
                url=url,
                api_key_env=str(entry.get("api_key_env") or "ATLAS_API_KEY"),
            ))

    unique: list[ProbeSpec] = []
    seen: set[tuple[str, str]] = set()
    for spec in specs:
        marker = (spec.name, spec.url)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(spec)
    return unique


def _load_config() -> Any:
    from atlas.config import get_config

    return get_config()


def run_provider_probes(
    config: Any = None,
    *,
    live: bool = False,
    deadline_s: float | None = None,
    timeout_s: float | None = None,
    transport: _Transport | None = None,
) -> list[ProbeResult]:
    """Run the configured read-only provider probes.

    ``live=False`` (default) performs **zero** network I/O and returns ``[]``:
    targets are not resolved, so the disabled path cannot touch config, sockets
    or credentials. With ``live=True`` the batch is bounded by ``timeout_s`` per
    probe (default 5 s) and one monotonic ``deadline_s`` (default 15 s). Probes
    that cannot start before the deadline are ``skip/skipped``; a probe that
    runs out of its slice is ``fail/timeout``. A probe crash is captured as
    ``fail/unreachable`` and never aborts the remaining probes.

    ``transport(url, headers=..., timeout=...) -> int`` is a test seam for pure
    classification logic only; production callers must leave it ``None``.
    """
    if not live:
        return []
    cfg = config if config is not None else _load_config()
    specs = probe_specs_from_config(cfg)
    if not specs:
        return []

    per_probe = (
        DEFAULT_PROBE_TIMEOUT_S
        if timeout_s is None
        else max(_MIN_PROBE_TIMEOUT_S, float(timeout_s))
    )
    total = DEFAULT_TOTAL_DEADLINE_S if deadline_s is None else max(0.0, float(deadline_s))
    deadline = time.monotonic() + total

    results: list[ProbeResult] = []
    for spec in specs:
        if deadline - time.monotonic() <= _MIN_PROBE_TIMEOUT_S:
            results.append(ProbeResult(spec.name, SKIP, SKIPPED, "总 deadline 已耗尽；跳过", 0))
            continue
        try:
            results.append(probe_endpoint(
                spec.name,
                spec.url,
                api_key_env=spec.api_key_env,
                header=spec.header,
                scheme=spec.scheme,
                timeout_s=per_probe,
                deadline=deadline,
                transport=transport,
            ))
        except Exception as exc:  # noqa: BLE001 - the batch must survive any probe bug
            results.append(ProbeResult(
                spec.name, FAIL, UNREACHABLE, f"探针内部错误：{type(exc).__name__}", 0,
            ))
    return results
