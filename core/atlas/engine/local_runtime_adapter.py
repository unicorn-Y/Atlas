"""Atlas-managed ``llama.cpp`` runtime adapter.

The router's four ``/api/local/models/llama/*`` endpoints are thin wrappers over
this adapter; every lifecycle decision lives here:

* configuration validation and persistence (user settings ``llama_cpp`` key —
  the same data shape the router wrote before, so existing settings keep
  working),
* executable validation (:mod:`atlas.engine.local_runtime.binaries`): absolute
  regular file, native PE/ELF/Mach-O magic, release-name allowlist, no ``..`` and
  no UNC paths, facts only — the binary is never executed during validation,
* isolated runtime artifacts under ``DATA_ROOT/local-runtime/{logs,run,cache}``,
  with credential-shaped environment variables stripped from the child,
* one managed process with a ``threading.RLock`` (idempotent start/stop, safe
  restart, and a 409 instead of ever killing a process we do not own),
* readiness = bounded loopback probes (``/health`` + model list/``/props``) with
  immediate failure when the process exits, and a completion ``touch`` as the
  activation proof,
* stable model identity (``llama-cpp:<stem>-<digest8>``) that survives restarts,
  port changes, and binary swaps, and never exposes the full path as an id.

Non-llama-runtime capabilities (runtime install, model downloads, HF search,
sideload/delete) stay explicitly unsupported; ``status()`` reports llama.cpp as
supported when a valid binary + model are configured.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas.engine.local_runtime import processes as process_module
from atlas.engine.local_runtime import readiness as readiness_module
from atlas.engine.local_runtime.binaries import (
    BinarySpec,
    BinaryValidationError,
    validate_llama_binary,
)
from atlas.engine.local_runtime.data_root import DataRootError, LocalRuntimePaths
from atlas.engine.local_runtime.identity import (
    GGUFIdentity,
    GGUFIdentityError,
    model_identity,
)
from atlas.engine.local_runtime.processes import ManagedProcess, ProcessRunner
from atlas.engine.local_runtime.readiness import (
    ProcessExitedError,
    ReadinessError,
    ReadinessTimeout,
)

UNSUPPORTED_REASON = (
    "Atlas 不提供本地运行时安装/模型下载能力；"
    "llama.cpp 可直接使用本机已安装的 llama-server 与 GGUF 模型。"
)

DEFAULT_PORT = 8080
DEFAULT_READINESS_DEADLINE_S = 30.0
DEFAULT_STOP_GRACE_S = 8.0
LLAMA_LOG_NAME = "llama-server.log"


class LocalRuntimeError(RuntimeError):
    """Adapter failure with an HTTP status the router maps 1:1."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class NotFoundError(LocalRuntimeError):
    status_code = 404


class InvalidRequestError(LocalRuntimeError):
    status_code = 400


class ConflictError(LocalRuntimeError):
    status_code = 409


@dataclass
class ActivationReport:
    """Result shape retained for the existing local-model API."""

    model_id: str
    ok: bool = False
    base_url: str | None = None
    server_ok: bool = False
    model_ready: bool = False
    tool_call_ok: bool = False
    detail: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id, "ok": self.ok, "base_url": self.base_url,
            "server_ok": self.server_ok, "model_ready": self.model_ready,
            "tool_call_ok": self.tool_call_ok, "detail": self.detail,
            "diagnostics": self.diagnostics, "duration_ms": self.duration_ms,
            "supported": True,
        }


def _invalid(message: str) -> InvalidRequestError:
    return InvalidRequestError(message, status_code=422)


def _validate_port(value: Any) -> int:
    if isinstance(value, bool):
        raise _invalid("端口必须是 1 到 65535 之间的整数。")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise _invalid("端口必须是 1 到 65535 之间的整数。") from exc
    if not 1 <= port <= 65535:
        raise _invalid("端口必须在 1 到 65535 之间。")
    return port


def _looks_like_bind_conflict(text: str) -> bool:
    lowered = (text or "").lower()
    markers = (
        "address already in use",
        "address in use",
        "failed to bind",
        "bind failed",
        "only one usage of each socket address",
        "10048",
    )
    return any(marker in lowered for marker in markers)


class LocalRuntimeAdapter:
    """Owns one managed llama.cpp server and the local model identity surface.

    ``config`` keeps the historical positional signature (``server.py`` passes
    ``cfg.get("local_runtime", {})``). Everything else is keyword-only so tests
    can inject a temporary data root, a script-backed process runner, a clock,
    an alternate settings file, and the readiness module.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        data_root: str | Path | None = None,
        process_runner: ProcessRunner | None = None,
        readiness: Any = None,
        clock: Callable[[], float] | None = None,
        settings_path: str | Path | None = None,
    ):
        self.config = dict(config or {})
        self._data_root = data_root
        self._runner = process_runner or ProcessRunner()
        self._readiness = readiness or readiness_module
        self._clock = clock or time.monotonic
        self._settings_path = Path(settings_path) if settings_path is not None else None
        self._lock = threading.RLock()
        self._process: ManagedProcess | None = None
        self._server_meta: dict[str, Any] = {}
        self._paths_value: LocalRuntimePaths | None = None
        self._binary_cache: dict[tuple[Any, ...], BinarySpec] = {}
        self._model_cache: dict[tuple[Any, ...], GGUFIdentity] = {}

    # ── paths / configuration ────────────────────────────────

    def _paths(self) -> LocalRuntimePaths:
        if self._paths_value is None:
            self._paths_value = LocalRuntimePaths.resolve(self._data_root)
        return self._paths_value

    def _settings(self) -> dict[str, Any]:
        try:
            from atlas.config import load_user_settings

            data = load_user_settings(self._settings_path)
        except (OSError, ValueError, RuntimeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _effective_config(self) -> dict[str, Any]:
        """Constructor config (atlas.toml) overlaid by persisted user settings."""
        persisted = self._settings().get("llama_cpp")
        if not isinstance(persisted, dict):
            persisted = {}
        merged: dict[str, Any] = {**self.config, **persisted}
        binary = merged.get("binary_path")
        model = merged.get("model_path")
        try:
            port = int(merged.get("port") or DEFAULT_PORT)
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        if not 1 <= port <= 65535:
            port = DEFAULT_PORT
        try:
            deadline = float(merged.get("readiness_deadline_s")
                             or self.config.get("readiness_deadline_s")
                             or DEFAULT_READINESS_DEADLINE_S)
        except (TypeError, ValueError):
            deadline = DEFAULT_READINESS_DEADLINE_S
        try:
            grace = float(merged.get("stop_grace_s")
                          or self.config.get("stop_grace_s")
                          or DEFAULT_STOP_GRACE_S)
        except (TypeError, ValueError):
            grace = DEFAULT_STOP_GRACE_S
        return {
            "binary_path": str(binary).strip() if isinstance(binary, str) else "",
            "model_path": str(model).strip() if isinstance(model, str) else "",
            "port": port,
            "readiness_deadline_s": max(0.1, deadline),
            "stop_grace_s": max(0.1, grace),
        }

    @staticmethod
    def _base_url(port: int) -> str:
        return f"http://127.0.0.1:{port}/v1"

    @staticmethod
    def _root_url(port: int) -> str:
        return f"http://127.0.0.1:{port}"

    # ── readiness facade (injectable) ────────────────────────

    def _ready(self, name: str, *args: Any, **kwargs: Any) -> Any:
        function = getattr(self._readiness, name, None)
        if function is None:
            function = getattr(readiness_module, name)
        return function(*args, **kwargs)

    # ── validation caches ────────────────────────────────────

    def _binary_spec(self, raw: str) -> BinarySpec:
        candidate = Path(raw).expanduser()
        try:
            stat = candidate.stat()
        except OSError:
            return validate_llama_binary(raw)  # raises the diagnosable error
        key = (str(candidate), stat.st_mtime_ns, stat.st_size)
        cached = self._binary_cache.get(key)
        if cached is not None:
            return cached
        spec = validate_llama_binary(raw)
        self._binary_cache = {key: spec}
        return spec

    def _model_spec(self, raw: str) -> GGUFIdentity:
        candidate = Path(raw).expanduser()
        try:
            stat = candidate.stat()
        except OSError:
            return model_identity(raw)
        key = (str(candidate), stat.st_mtime_ns, stat.st_size)
        cached = self._model_cache.get(key)
        if cached is not None:
            return cached
        ident = model_identity(raw)
        self._model_cache = {key: ident}
        return ident

    # ── status / configuration surface ───────────────────────

    def configure(self, update: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist ``binary_path`` / ``model_path`` / ``port``."""
        update = dict(update or {})
        with self._lock:
            settings = self._settings()
            current = settings.get("llama_cpp")
            persisted: dict[str, Any] = dict(current) if isinstance(current, dict) else {}
            changed = False
            if update.get("binary_path") is not None:
                try:
                    spec = self._binary_spec(str(update["binary_path"]))
                except BinaryValidationError as exc:
                    raise _invalid(f"llama-server 可执行文件不可用：{exc}") from exc
                persisted["binary_path"] = str(spec.resolved_path)
                changed = True
            if update.get("model_path") is not None:
                try:
                    ident = self._model_spec(str(update["model_path"]))
                except GGUFIdentityError as exc:
                    raise _invalid(f"GGUF 模型不可用：{exc}") from exc
                persisted["model_path"] = str(ident.path)
                changed = True
            if update.get("port") is not None:
                persisted["port"] = _validate_port(update["port"])
                changed = True
            if not changed:
                return self.status()
            settings["llama_cpp"] = persisted
            try:
                from atlas.config import save_user_settings

                save_user_settings(settings, self._settings_path)
            except OSError as exc:
                raise LocalRuntimeError(f"无法保存本地运行配置：{exc}") from exc
            return self.status()

    def status(self) -> dict[str, Any]:
        """Current state; never raises and never includes env/credentials."""
        with self._lock:
            cfg = self._effective_config()
            paths = self._paths()
            binary_raw = cfg["binary_path"]
            model_raw = cfg["model_path"]
            model_ident: GGUFIdentity | None = None
            binary_error: str | None = None
            model_error: str | None = None
            if binary_raw:
                try:
                    self._binary_spec(binary_raw)
                except (BinaryValidationError, OSError, ValueError) as exc:
                    binary_error = str(exc)
            if model_raw:
                try:
                    model_ident = self._model_spec(model_raw)
                except (GGUFIdentityError, OSError, ValueError) as exc:
                    model_error = str(exc)

            configured = bool(binary_raw and model_raw)
            supported = configured and binary_error is None and model_error is None
            base_url = self._base_url(cfg["port"])
            proc = self._process
            managed_alive = proc is not None and proc.poll() is None
            healthy = False
            if configured:
                try:
                    healthy = bool(self._ready("is_healthy", base_url))
                except Exception:  # noqa: BLE001 - status() is a non-raising surface
                    healthy = False
            running = managed_alive or healthy
            server: dict[str, Any] = {
                "running": running,
                "managed": managed_alive,
                "healthy": healthy,
            }
            if managed_alive and proc is not None:
                server["pid"] = proc.pid
            elif proc is not None and not managed_alive:
                server["exit_code"] = proc.poll()

            if not configured:
                detail = "请先配置 llama-server 可执行文件与 GGUF 模型文件。"
            elif binary_error is not None:
                detail = f"llama-server 可执行文件不可用：{binary_error}"
            elif model_error is not None:
                detail = f"GGUF 模型不可用：{model_error}"
            elif healthy:
                detail = "llama.cpp 服务运行中。"
            else:
                detail = "llama.cpp 已配置，服务未启动。"

            models = self._model_items(paths, model_ident)
            return {
                "supported": supported,
                "enabled": configured,
                "backend": "llama.cpp",
                "base_url": base_url,
                "models_dir": str(paths.models),
                "server": server,
                "models": models,
                "detail": detail,
                # Legacy flat fields kept for the settings panel contract
                # (frontend/src/renderer/components/settings/LocalModelsPanel.tsx).
                "binary_path": binary_raw,
                "model_path": model_raw,
                "port": cfg["port"],
                "running": running,
                "managed": managed_alive,
                "healthy": healthy,
            }

    def _model_items(self, paths: LocalRuntimePaths,
                     configured: GGUFIdentity | None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(ident: GGUFIdentity) -> None:
            if ident.model_id in seen:
                return
            seen.add(ident.model_id)
            items.append({
                "id": ident.model_id,
                "name": ident.stem,
                "path": str(ident.path),
                "size": ident.size,
                "digest": ident.digest,
                "digest8": ident.digest8,
            })

        if configured is not None:
            add(configured)
        try:
            staged = sorted(paths.models.glob("*.gguf"))
        except OSError:
            staged = []
        for file in staged:
            try:
                add(self._model_spec(str(file)))
            except (GGUFIdentityError, OSError, ValueError):
                continue
        return items

    # ── process lifecycle ────────────────────────────────────

    def _wait_ready(self, port: int, deadline_s: float, process: ManagedProcess) -> None:
        self._ready(
            "wait_ready",
            self._root_url(port),
            deadline_s=deadline_s,
            interval_s=0.05,
            process=process,
        )

    def _idempotent_payload(self, ident: GGUFIdentity, port: int,
                            process: ManagedProcess, *, already_running: bool) -> dict[str, Any]:
        """Start response keeps both the new fields and the legacy status shape."""
        return {
            **self.status(),
            "ok": True,
            "base_url": self._base_url(port),
            "pid": process.pid,
            "healthy": True,
            "model_id": ident.model_id,
            "already_running": already_running,
        }

    def start_server(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Validate, spawn, and wait for readiness; idempotent while healthy."""
        with self._lock:
            effective = self._effective_config()
            override = dict(cfg or {})
            if override.get("binary_path") is not None:
                try:
                    spec = self._binary_spec(str(override["binary_path"]))
                except BinaryValidationError as exc:
                    raise _invalid(f"llama-server 可执行文件不可用：{exc}") from exc
                effective["binary_path"] = str(spec.resolved_path)
            if override.get("model_path") is not None:
                try:
                    ident = self._model_spec(str(override["model_path"]))
                except GGUFIdentityError as exc:
                    raise _invalid(f"GGUF 模型不可用：{exc}") from exc
                effective["model_path"] = str(ident.path)
            if override.get("port") is not None:
                effective["port"] = _validate_port(override["port"])
            if override.get("readiness_deadline_s") is not None:
                try:
                    effective["readiness_deadline_s"] = max(
                        0.1, float(override["readiness_deadline_s"]))
                except (TypeError, ValueError) as exc:
                    raise _invalid("readiness_deadline_s 必须是正数。") from exc

            if not effective["binary_path"] or not effective["model_path"]:
                raise _invalid("请先配置 llama-server 可执行文件与 GGUF 模型文件。")
            try:
                spec = self._binary_spec(effective["binary_path"])
            except BinaryValidationError as exc:
                raise _invalid(f"llama-server 可执行文件不可用：{exc}") from exc
            try:
                ident = self._model_spec(effective["model_path"])
            except GGUFIdentityError as exc:
                raise _invalid(f"GGUF 模型不可用：{exc}") from exc

            port = effective["port"]
            base_url = self._base_url(port)

            proc = self._process
            if proc is not None and proc.poll() is None:
                same_model = self._server_meta.get("model", {}).get("model_id") == ident.model_id
                same_binary = (self._server_meta.get("binary", {}).get("resolved_path")
                               == str(spec.resolved_path))
                if self._ready("is_healthy", base_url) and same_model and same_binary:
                    return self._idempotent_payload(ident, port, proc, already_running=True)
                # Alive but unhealthy or serving an older model/binary: stop the old
                # incarnation before restarting (safe restart, never two servers).
                proc.stop(grace_s=effective["stop_grace_s"])
            if self._process is not None:
                self._process.stop(grace_s=effective["stop_grace_s"])
                self._process = None
                self._server_meta = {}

            if process_module.port_is_open(port):
                raise ConflictError(
                    f"端口 {port} 已被其他进程占用（非 Atlas 托管），已拒绝启动。",
                    status_code=409,
                )

            try:
                paths = self._paths().ensure()
                env = paths.child_env()
                log_path = paths.log_path(LLAMA_LOG_NAME)
            except (OSError, DataRootError) as exc:
                raise LocalRuntimeError(
                    f"无法创建隔离运行目录：{exc}", status_code=502) from exc
            argv = [
                str(spec.resolved_path),
                "--model", str(ident.path),
                "--host", "127.0.0.1",
                "--port", str(port),
                "--ctx-size", "8192",
            ]
            try:
                proc = self._runner.spawn(
                    argv, env=env, cwd=spec.resolved_path.parent, log_path=log_path)
            except (process_module.ProcessStartError, OSError) as exc:
                raise LocalRuntimeError(str(exc), status_code=502) from exc

            self._process = proc
            self._server_meta = {
                "binary": spec.to_dict(),
                "model": ident.to_dict(),
                "log_path": str(log_path),
            }
            try:
                self._wait_ready(port, effective["readiness_deadline_s"], proc)
            except ProcessExitedError as exc:
                tail = proc.log_tail_text()
                proc.stop(grace_s=effective["stop_grace_s"])
                self._process = None
                self._server_meta = {}
                if _looks_like_bind_conflict(tail):
                    raise ConflictError(
                        f"端口 {port} 启动时被占用（llama-server 绑定失败），已停止本次进程。",
                        status_code=409,
                    ) from exc
                raise LocalRuntimeError(str(exc), status_code=502) from exc
            except ReadinessTimeout as exc:
                proc.stop(grace_s=effective["stop_grace_s"])
                self._process = None
                self._server_meta = {}
                raise LocalRuntimeError(
                    f"{exc} 启动失败，已回滚并停止进程；日志见 {log_path}。",
                    status_code=502,
                ) from exc
            except ReadinessError as exc:
                proc.stop(grace_s=effective["stop_grace_s"])
                self._process = None
                self._server_meta = {}
                raise LocalRuntimeError(str(exc), status_code=502) from exc
            return self._idempotent_payload(ident, port, proc, already_running=False)

    def stop_server(self) -> dict[str, Any]:
        """Stop the Atlas-managed server; never terminate a process we did not spawn."""
        with self._lock:
            cfg = self._effective_config()
            port = cfg["port"]
            proc = self._process
            if proc is None:
                if process_module.port_is_open(port):
                    raise ConflictError(
                        f"端口 {port} 被其他进程占用（非 Atlas 托管），已拒绝终止。",
                        status_code=409,
                    )
                return {**self.status(), "ok": True, "stopped": False}
            was_alive = proc.poll() is None
            exit_code = proc.stop(grace_s=cfg["stop_grace_s"])
            self._process = None
            self._server_meta = {}
            if not was_alive and process_module.port_is_open(port):
                raise ConflictError(
                    f"Atlas 托管的 llama-server 已退出，端口 {port} 被其他进程占用，已拒绝终止。",
                    status_code=409,
                )
            return {**self.status(), "ok": True, "stopped": True, "exit_code": exit_code}

    # ── model staging / activation ───────────────────────────

    def _staged_index(self, cfg: dict[str, Any]) -> dict[str, GGUFIdentity]:
        index: dict[str, GGUFIdentity] = {}
        model_raw = cfg.get("model_path") or ""
        if model_raw:
            try:
                configured = self._model_spec(str(model_raw))
            except (GGUFIdentityError, OSError, ValueError):
                configured = None
            if configured is not None:
                index[configured.model_id] = configured
        try:
            staged = sorted(self._paths().models.glob("*.gguf"))
        except OSError:
            staged = []
        for file in staged:
            try:
                ident = self._model_spec(str(file))
            except (GGUFIdentityError, OSError, ValueError):
                continue
            index.setdefault(ident.model_id, ident)
        return index

    @staticmethod
    def _match_model(model_id: str, index: Mapping[str, GGUFIdentity]) -> GGUFIdentity | None:
        wanted = str(model_id or "").strip()
        if not wanted:
            return None
        if wanted in index:
            return index[wanted]
        for ident in index.values():
            if wanted == str(ident.path):
                return ident
        suffix = wanted.split(":", 1)[1] if ":" in wanted else wanted
        for ident in index.values():
            if suffix in {ident.stem, ident.model_id, ident.model_id.split(":", 1)[-1]}:
                return ident
        # Legacy ``llama-cpp:<stem>`` for the digest-bearing id of the same stem.
        for ident in index.values():
            if suffix == f"{ident.stem}-{ident.digest8}":
                return ident
        return None

    def _staged_or_raise(self, model_id: str) -> tuple[GGUFIdentity, dict[str, Any]]:
        cfg = self._effective_config()
        ident = self._match_model(model_id, self._staged_index(cfg))
        if ident is None:
            raise NotFoundError(
                f"本地模型 {model_id!r} 尚未下载或不可用。", status_code=404)
        return ident, cfg

    def staged_model_ids(self) -> list[str]:
        with self._lock:
            return list(self._staged_index(self._effective_config()).keys())

    def activate(self, model_id: str) -> ActivationReport:
        """Prove one staged model can answer through the running server."""
        started = self._clock()
        with self._lock:
            ident, cfg = self._staged_or_raise(model_id)
            port = cfg["port"]
            base_url = self._base_url(port)
            root = self._root_url(port)
            proc = self._process
            healthy = bool(self._ready("is_healthy", base_url))
            if not healthy:
                if proc is not None and proc.poll() is None:
                    try:
                        self._wait_ready(
                            port, min(cfg["readiness_deadline_s"], 10.0), proc)
                    except ReadinessError as exc:
                        raise ConflictError(
                            f"llama.cpp 服务尚未就绪：{exc}", status_code=409) from exc
                    healthy = True
                else:
                    raise ConflictError(
                        "请先启动 llama.cpp 服务并等待其就绪。", status_code=409)

            load_result: dict[str, Any] | None = None
            configured = None
            try:
                configured = self._model_spec(cfg["model_path"]) if cfg["model_path"] else None
            except (GGUFIdentityError, OSError, ValueError):
                configured = None
            if configured is None or configured.model_id != ident.model_id:
                load_result = self._ready("load_model", root, ident.stem)

            touch = self._ready("touch", root, model_id=ident.stem)
            if not (touch.get("ok") and touch.get("method") == "chat.completions"):
                touch = self._ready("touch", root, model_id=ident.model_id)
            model_ready = bool(touch.get("ok") and touch.get("method") == "chat.completions")
            ok = healthy and model_ready
            duration_ms = int(max(0.0, self._clock() - started) * 1000)
            binary_facts: dict[str, Any] | None = None
            try:
                if cfg["binary_path"]:
                    binary_facts = self._binary_spec(cfg["binary_path"]).to_dict()
            except (BinaryValidationError, OSError, ValueError):
                binary_facts = None
            return ActivationReport(
                model_id=ident.model_id,
                ok=ok,
                base_url=base_url,
                server_ok=healthy,
                model_ready=model_ready,
                tool_call_ok=model_ready,
                detail={
                    "identity": ident.to_dict(),
                    "touch": touch,
                    "load": load_result,
                    "binary": binary_facts,
                },
                diagnostics=[] if ok else ["llama.cpp completion touch 未通过。"],
                duration_ms=duration_ms,
            )

    def eject(self, model_id: str) -> dict[str, Any]:
        """Ask a router-mode server to unload one staged model."""
        with self._lock:
            ident, cfg = self._staged_or_raise(model_id)
            base_url = self._base_url(cfg["port"])
            if not self._ready("is_healthy", base_url):
                return {
                    "ok": True,
                    "model_id": ident.model_id,
                    "name": ident.stem,
                    "ejected": False,
                    "detail": "llama.cpp 服务未运行，无需卸载。",
                }
            result = self._ready("unload_model", self._root_url(cfg["port"]), ident.stem)
            if not result.get("ok"):
                result = self._ready("unload_model",
                    self._root_url(cfg["port"]), ident.model_id)
            if not result.get("ok"):
                raise LocalRuntimeError(
                    f"卸载模型 {ident.stem} 失败（HTTP {result.get('status')}）。",
                    status_code=502,
                )
            return {
                "ok": True,
                "model_id": ident.model_id,
                "name": ident.stem,
                "ejected": True,
            }

    def diagnostics(self, job_id: str | None = None) -> dict[str, Any]:
        """Non-raising support bundle: validated facts and paths, never env/log text."""
        with self._lock:
            cfg = self._effective_config()
            paths = self._paths()
            binary_facts: dict[str, Any] | None = None
            binary_error: str | None = None
            model_facts: dict[str, Any] | None = None
            model_error: str | None = None
            if cfg["binary_path"]:
                try:
                    binary_facts = self._binary_spec(cfg["binary_path"]).to_dict()
                except (BinaryValidationError, OSError, ValueError) as exc:
                    binary_error = str(exc)
            if cfg["model_path"]:
                try:
                    model_facts = self._model_spec(cfg["model_path"]).to_dict()
                except (GGUFIdentityError, OSError, ValueError) as exc:
                    model_error = str(exc)
            status = self.status()
            hints: list[str] = []
            if not cfg["binary_path"]:
                hints.append("配置 binary_path 指向本机 llama-server。")
            if not cfg["model_path"]:
                hints.append("配置 model_path 指向本机 .gguf 模型。")
            if binary_error:
                hints.append(f"binary_path 不可用：{binary_error}")
            if model_error:
                hints.append(f"model_path 不可用：{model_error}")
            if process_module.port_is_open(cfg["port"]) and not status["server"]["managed"]:
                hints.append(f"端口 {cfg['port']} 被非 Atlas 进程占用。")
            return {
                "supported": status["supported"],
                "backend": "llama.cpp",
                "server": status["server"],
                "config": {
                    "binary_path": cfg["binary_path"],
                    "model_path": cfg["model_path"],
                    "port": cfg["port"],
                    "binary": binary_facts,
                    "binary_error": binary_error,
                    "model": model_facts,
                    "model_error": model_error,
                },
                "paths": paths.describe(),
                "staged_model_ids": list(self._staged_index(cfg).keys()),
                "hints": hints,
                "job": None,
                "job_id": job_id,
            }

    # ── explicitly unsupported surface ───────────────────────

    @staticmethod
    def _unsupported() -> LocalRuntimeError:
        return LocalRuntimeError(UNSUPPORTED_REASON, status_code=501)

    def hardware(self) -> dict[str, Any]:
        return {"supported": False, "detail": UNSUPPORTED_REASON}

    def backends(self) -> dict[str, Any]:
        return {"supported": False, "backends": [], "detail": UNSUPPORTED_REASON}

    def catalog(self) -> dict[str, Any]:
        return {"supported": False, "models": [], "detail": UNSUPPORTED_REASON}

    def search_hf(self, query: str, limit: int = 20) -> dict[str, Any]:
        if not query.strip():
            return {"supported": False, "hits": [], "detail": UNSUPPORTED_REASON}
        raise self._unsupported()

    def search_repo_files(self, repo: str) -> dict[str, Any]:
        raise self._unsupported()

    def install_runtime(self, backend: str | None = None) -> dict[str, Any]:
        raise self._unsupported()

    def download(self, model_id: str, files: dict[str, Any] | None = None) -> dict[str, Any]:
        raise self._unsupported()

    def pause_download(self, job_id: str) -> dict[str, Any]:
        raise self._unsupported()

    def resume_download(self, job_id: str) -> dict[str, Any]:
        raise self._unsupported()

    def jobs_list(self) -> dict[str, Any]:
        return {"supported": False, "jobs": [], "detail": UNSUPPORTED_REASON}

    def job(self, job_id: str) -> dict[str, Any]:
        raise NotFoundError(f"Unknown local-runtime job {job_id}", status_code=404)

    def delete_model(self, model_id: str) -> dict[str, Any]:
        raise self._unsupported()

    def sideload(self, gguf_path: str) -> dict[str, Any]:
        raise self._unsupported()
