"""Readiness and liveness probes for a managed llama.cpp server.

The only address ever dialled is ``127.0.0.1:<port>`` derived from the configured
port: no proxy (``trust_env=False``), no redirects (``follow_redirects=False``),
no host name resolution (``localhost`` costs ~2s on Windows via IPv6 fallback and
can be poisoned by hosts files).

Readiness is bounded by a deadline and fails immediately when the managed process
exits, so a broken binary maps to "process exited" instead of a 30-second hang.
A 200 from ``/health`` alone is not treated as ready: the server must also answer
``/v1/models`` with a model list or ``/props`` with a JSON object. ``touch()``
performs one real completion (or ``/props`` when no model id is supplied) as the
"the model can actually answer" proof.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

HOST = "127.0.0.1"


class ReadinessError(RuntimeError):
    """The managed server did not become ready; the adapter maps this to 502."""


class ProcessExitedError(ReadinessError):
    """The managed process exited before readiness was proven."""

    def __init__(self, exit_code: int | None, message: str | None = None,
                 log_path: str | None = None):
        self.exit_code = exit_code
        self.log_path = log_path
        detail = message or f"llama-server 启动后退出（exit code {exit_code}）。"
        if log_path:
            detail = f"{detail} 日志见 {log_path}"
        super().__init__(detail)


class ReadinessTimeout(ReadinessError):  # noqa: N818 - public name kept for adapter/tests
    """The deadline elapsed before the server answered the readiness probes."""

    def __init__(self, deadline_s: float, message: str | None = None):
        self.deadline_s = deadline_s
        super().__init__(message or f"llama-server 在 {deadline_s:.0f} 秒内未就绪。")


def server_root(base_url: str) -> str:
    """Validate *base_url* and return the loopback root (``http://127.0.0.1:port``)."""
    try:
        parts = urlsplit(str(base_url))
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"非法本地服务地址：{base_url!r}") from exc
    if parts.scheme != "http" or parts.hostname != HOST or not port:
        raise ValueError(f"本地服务地址必须固定为 http://{HOST}:<port>：{base_url!r}")
    if not 1 <= port <= 65535:
        raise ValueError(f"非法本地服务端口：{port}")
    return f"http://{HOST}:{port}"


def _client(timeout_s: float) -> httpx.Client:
    return httpx.Client(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_s, connect=min(timeout_s, 1.0)),
    )


def _models_payload_ok(payload: Any) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("data"), list)


def _probe_once(client: httpx.Client, root: str) -> bool:
    try:
        health = client.get(f"{root}/health")
    except httpx.HTTPError:
        return False
    if health.status_code != 200:
        return False
    try:
        models = client.get(f"{root}/v1/models")
        if models.status_code == 200:
            try:
                if _models_payload_ok(models.json()):
                    return True
            except ValueError:
                pass
        props = client.get(f"{root}/props")
        if props.status_code == 200:
            try:
                return isinstance(props.json(), dict)
            except ValueError:
                return False
        return False
    except httpx.HTTPError:
        return False


def probe(base_url: str, *, timeout_s: float = 1.5) -> bool:
    """One readiness probe: ``/health`` 200 plus a model list or ``/props`` dict."""
    root = server_root(base_url)
    with _client(timeout_s) as client:
        return _probe_once(client, root)


def is_healthy(base_url: str | None, *, timeout_s: float = 1.0) -> bool:
    """Non-raising boolean form used by ``status()``."""
    if not base_url:
        return False
    try:
        return probe(str(base_url), timeout_s=timeout_s)
    except (ValueError, OSError):
        return False


def _exit_code(process: Any) -> int | None:
    """Exit code of the managed process, or ``None`` while it is alive."""
    if process is None:
        return None
    poll = getattr(process, "poll", None)
    if callable(poll):
        try:
            return poll()
        except Exception:  # noqa: BLE001 - a liveness probe must never raise
            return None
    if callable(process):
        try:
            return process()
        except Exception:  # noqa: BLE001 - a liveness probe must never raise
            return None
    return None


def wait_ready(
    base_url: str,
    *,
    deadline_s: float = 30.0,
    interval_s: float = 0.1,
    timeout_s: float = 2.0,
    process: Any = None,
    probe: Callable[[str], bool] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Block until ready, the process exits, or the deadline elapses.

    Raises :class:`ProcessExitedError` / :class:`ReadinessTimeout`. The clock, sleep
    and probe functions are injectable for deterministic tests; production defaults
    are ``time.monotonic``, ``time.sleep`` and the two-endpoint loopback probe.
    """
    root = server_root(base_url)
    now = clock or time.monotonic
    wait = sleep or time.sleep
    interval = max(0.01, float(interval_s))
    deadline = now() + max(0.0, float(deadline_s))
    log_path = str(getattr(process, "log_path", "") or "") or None
    with _client(timeout_s) as client:
        check = probe or (lambda candidate: _probe_once(client, candidate))
        while True:
            code = _exit_code(process)
            if code is not None:
                raise ProcessExitedError(code, log_path=log_path)
            if check(root):
                return
            remaining = deadline - now()
            if remaining <= 0:
                raise ReadinessTimeout(float(deadline_s))
            wait(min(interval, remaining))


def touch(base_url: str, *, model_id: str | None = None,
          timeout_s: float = 30.0) -> dict[str, Any]:
    """Keepalive/readiness touch: one completion, falling back to ``/props``.

    Returns ``{ok, method, status, model}``. ``method == "chat.completions"``
    means the server generated tokens for *model_id* (the activation proof);
    ``"props"`` means only the metadata endpoint answered.
    """
    root = server_root(base_url)
    result: dict[str, Any] = {"ok": False, "method": None, "status": None, "model": model_id}
    with _client(timeout_s) as client:
        if model_id:
            try:
                response = client.post(
                    f"{root}/v1/chat/completions",
                    json={
                        "model": model_id,
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_tokens": 8,
                        "temperature": 0,
                    },
                )
                result["status"] = response.status_code
                if response.status_code == 200:
                    payload = response.json()
                    choices = payload.get("choices") if isinstance(payload, dict) else None
                    if isinstance(choices, list) and choices:
                        return {**result, "ok": True, "method": "chat.completions"}
            except (httpx.HTTPError, ValueError):
                pass
        try:
            response = client.get(f"{root}/props")
            result["status"] = response.status_code
            if response.status_code == 200 and isinstance(response.json(), dict):
                return {**result, "ok": True, "method": "props"}
        except (httpx.HTTPError, ValueError):
            pass
    return result


def load_model(base_url: str, model_id: str, *, timeout_s: float = 60.0) -> dict[str, Any]:
    """Ask a router-mode server to load *model_id* (no-op for single-model servers)."""
    return _post(base_url, "/models/load", {"model": model_id}, timeout_s=timeout_s)


def unload_model(base_url: str, model_id: str, *, timeout_s: float = 60.0) -> dict[str, Any]:
    """Ask a router-mode server to unload *model_id*."""
    return _post(base_url, "/models/unload", {"model": model_id}, timeout_s=timeout_s)


def _post(base_url: str, route: str, body: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
    root = server_root(base_url)
    result: dict[str, Any] = {"ok": False, "status": None}
    with _client(timeout_s) as client:
        try:
            response = client.post(f"{root}{route}", json=body)
        except httpx.HTTPError as exc:
            result["detail"] = str(exc)
            return result
    result["status"] = response.status_code
    if response.status_code == 200:
        result["ok"] = True
    else:
        result["detail"] = f"HTTP {response.status_code}"
    return result
