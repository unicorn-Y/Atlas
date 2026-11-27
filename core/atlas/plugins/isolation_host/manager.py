"""Parent side of the out-of-process plugin host.

``PluginHostManager`` owns one worker process: it generates the channel token,
spawns ``python -m atlas.plugins.isolation_host.worker`` with the core package on
``PYTHONPATH`` (so any cwd works), performs the authenticated handshake, and
serializes request/response pairs from any parent thread.

Failure policy, in one place:

* a worker that exits while a call is pending raises :class:`HostCrashed` with
  its return code — the parent itself never dies and never leaks the process;
* a call that misses its deadline is force-recycled (``terminate`` → wait the
  shutdown grace → ``kill``) and raises :class:`HostTimeout`;
* a frame that is not valid JSON-RPC raises :class:`HostProtocolError` and the
  offending process is terminated;
* :meth:`restart` re-spawns the same package/capabilities at most
  ``max_restarts`` times, then :class:`HostRestartExhausted`.

The implementation is synchronous on purpose: ``subprocess.Popen`` plus one
daemon reader thread and one ``queue.Queue`` per in-flight request. That is
Windows-friendly (no selectors) and lets callers use the manager from plain
threads as well as from ``asyncio.to_thread``.
"""

from __future__ import annotations

import itertools
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import atlas
from atlas.plugins.isolation_host import auth, protocol
from atlas.plugins.isolation_host.errors import (
    CapabilityDenied,
    HostCrashed,
    HostError,
    HostNotRunning,
    HostProtocolError,
    HostRestartExhausted,
    HostStartError,
    HostTimeout,
)
from atlas.plugins.isolation_host.protocol import (
    PROTOCOL_VERSION,
    HandshakeRequest,
    HandshakeResult,
    ProtocolError,
    decode_message,
    encode_message,
    make_request,
)

logger = logging.getLogger(__name__)

#: The import root the child needs; derived from the running package so an
#: editable install, a wheel install and a source checkout all resolve.
_CORE_DIR = Path(atlas.__file__).resolve().parent.parent

#: Stderr lines kept for a redacted excerpt in start-failure messages.
_STDERR_LINES = 40
_STDERR_LINE_CHARS = 500
_STDERR_EXCERPT_CHARS = 500

#: Sentinel queued to every waiter when the reader observes EOF.
_WORKER_EXIT = object()


def _psutil() -> Any:
    """The optional process-tree helper; ``psutil`` is an Atlas dependency.

    A venv launcher may re-exec the interpreter as a child, so signalling only
    the Popen pid would leave the real worker running. When psutil is missing
    the manager degrades to signalling the direct child instead of failing.
    """
    try:
        import psutil
    except ImportError:
        return None
    return psutil


class PluginHostManager:
    """Own one isolated plugin worker and route calls to it."""

    def __init__(
        self,
        *,
        python: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        start_timeout: float = 20.0,
        call_timeout: float = 30.0,
        shutdown_grace: float = 3.0,
        max_restarts: int = 2,
    ) -> None:
        if start_timeout <= 0 or call_timeout <= 0 or shutdown_grace <= 0:
            raise ValueError("host timeouts must be positive")
        if max_restarts < 0:
            raise ValueError("max_restarts must not be negative")
        self._python = python or sys.executable
        self._cwd = Path(cwd) if cwd is not None else None
        self._env = dict(env or {})
        self._start_timeout = float(start_timeout)
        self._call_timeout = float(call_timeout)
        self._shutdown_grace = float(shutdown_grace)
        self._max_restarts = int(max_restarts)

        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiters: dict[int, queue.Queue[Any]] = {}
        self._unmatched: deque[dict[str, Any]] = deque(maxlen=32)

        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_LINES)
        self._token = ""
        self._state = "stopped"
        self._stopping = False
        self._exit_seen = False
        self._protocol_failure: str | None = None
        self._last_returncode: int | None = None
        self._crashes = 0
        self._restarts = 0

        self._package_dir: Path | None = None
        self._requested_capabilities: tuple[str, ...] = ()
        self._plugin_name = ""
        self._granted: tuple[str, ...] = ()
        self._plugin = ""

    # -- lifecycle -------------------------------------------------------------------------

    def start(
        self, package_dir: Path, *, capabilities: Sequence[str] = (), plugin_name: str = "",
    ) -> dict[str, Any]:
        """Start a worker for ``package_dir`` and complete the authenticated handshake."""
        package = Path(package_dir).expanduser().resolve()
        if not package.is_dir():
            raise HostStartError(f"plugin package directory not found: {package}")
        names: list[str] = []
        for name in capabilities:
            if not protocol.is_valid_capability_name(name):
                raise HostStartError(f"invalid capability name: {name!r}")
            if name not in names:
                names.append(name)
        self._retire_process(state="dead")
        result = self._spawn(package, tuple(names), plugin_name)
        with self._state_lock:
            self._package_dir = package
            self._requested_capabilities = tuple(names)
            self._plugin_name = plugin_name
            self._restarts = 0
            self._crashes = 0
        return result

    def restart(self) -> dict[str, Any]:
        """Re-spawn the last package/capabilities within ``max_restarts``."""
        with self._state_lock:
            package = self._package_dir
            capabilities = self._requested_capabilities
            plugin_name = self._plugin_name
            restarts = self._restarts
            if package is None:
                raise HostNotRunning("no plugin package has been started")
            exhausted = restarts >= self._max_restarts
        if exhausted:
            # ``dead`` must mean no worker is left behind, even when the caller
            # exhausted restarts on a still-healthy host.
            self._retire_process(state="dead")
            raise HostRestartExhausted(
                f"plugin host already restarted {restarts} time(s); "
                f"max_restarts={self._max_restarts}"
            )
        self._retire_process(state="dead")
        result = self._spawn(package, capabilities, plugin_name)
        with self._state_lock:
            self._restarts += 1
        return result

    def stop(self, *, force: bool = False) -> dict[str, Any]:
        """Stop the worker gracefully, then terminate/kill; safe to call twice."""
        with self._state_lock:
            proc = self._proc
            state = self._state
        if proc is None:
            with self._state_lock:
                if self._state != "dead":
                    self._state = "stopped"
                return self._status_locked()
        with self._state_lock:
            self._stopping = True
        if not force and state == "ready" and proc.poll() is None:
            self._shutdown_gracefully(proc)
        self._terminate(proc)
        self._join_threads()
        if proc.poll() is not None:
            self._close_streams(proc)
        with self._state_lock:
            if proc.returncode is not None:
                self._last_returncode = proc.returncode
            if self._proc is proc:
                self._proc = None
            self._state = "stopped"
            return self._status_locked()

    def __enter__(self) -> PluginHostManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.stop()

    def __del__(self) -> None:
        """Last-resort kill; ``stop()`` is the supported teardown path."""
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError as exc:
                logger.debug("could not kill a leaked plugin host process: %s", type(exc).__name__)

    # -- calls -----------------------------------------------------------------------------

    def call(
        self, capability: str, payload: dict[str, Any] | None = None, *,
        timeout: float | None = None,
    ) -> Any:
        """Invoke one granted plugin capability and return its JSON result."""
        if not isinstance(capability, str) or not capability:
            raise ValueError("capability must be a non-empty string")
        body = {} if payload is None else payload
        if not isinstance(body, dict):
            raise ValueError("payload must be a dictionary")
        params = {"capability": capability, "payload": body}
        try:
            protocol.encode_message(protocol.make_request(0, "invoke", params))
        except protocol.ProtocolError as exc:
            raise ValueError(f"payload cannot form a plugin-host frame: {exc}") from exc
        return self._locked_request("invoke", params, timeout=timeout, capability=capability)

    def ping(self) -> dict[str, Any]:
        """Probe the worker process; returns ``{"pong", "pid", "protocol"}``."""
        result = self._locked_request("ping", None, timeout=None)
        if not isinstance(result, dict):
            raise HostProtocolError("ping returned a non-object result")
        return result

    def _locked_request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float | None,
        capability: str | None = None,
    ) -> Any:
        budget = self._call_timeout if timeout is None else float(timeout)
        if budget <= 0:
            raise ValueError("timeout must be positive")
        if not self._request_lock.acquire(timeout=budget):
            raise HostTimeout("another plugin-host call is still in flight", timeout=budget)
        deadline = time.monotonic() + budget
        try:
            self._require_running()
            request_id = next(self._ids)
            reply = self._exchange(
                request_id,
                make_request(request_id, method, params),
                deadline,
                timeout=budget,
                phase=method,
            )
            if "error" in reply:
                if capability is not None:
                    self._raise_remote(reply.get("error"), capability)
                raise HostError(self._describe_error(reply))
            return reply.get("result")
        except (HostTimeout, HostProtocolError):
            self._force_stop()
            raise
        finally:
            self._request_lock.release()

    def _exchange(
        self,
        request_id: int,
        message: dict[str, Any],
        deadline: float,
        *,
        timeout: float,
        phase: str,
    ) -> dict[str, Any]:
        # Register the waiter BEFORE writing the frame: an instant worker answer
        # must never race past the lookup table and vanish into the late-response
        # cache, leaving the caller to time out.
        waiter: queue.Queue[Any] = queue.Queue()
        with self._state_lock:
            if self._exit_seen:
                raise self._exit_error()
            self._waiters[request_id] = waiter
        try:
            try:
                self._send(message)
            except ProtocolError as exc:
                raise HostProtocolError(f"cannot encode the {phase} request: {exc}") from exc
            return self._await_response(waiter, deadline, timeout=timeout, phase=phase)
        finally:
            with self._state_lock:
                self._waiters.pop(request_id, None)

    def _await_response(
        self, waiter: queue.Queue[Any], deadline: float, *, timeout: float, phase: str,
    ) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HostTimeout(
                f"plugin host did not answer {phase} within {timeout:g}s", timeout=timeout,
            )
        try:
            item = waiter.get(timeout=remaining)
        except queue.Empty:
            raise HostTimeout(
                f"plugin host did not answer {phase} within {timeout:g}s", timeout=timeout,
            ) from None
        if item is _WORKER_EXIT:
            raise self._exit_error()
        return item

    def _require_running(self) -> subprocess.Popen[bytes]:
        with self._state_lock:
            proc = self._proc
            state = self._state
            returncode = self._last_returncode
        if proc is None or state in {"stopped", "dead"}:
            raise HostNotRunning(f"plugin host is not running (state={state})")
        if state != "ready":
            raise HostCrashed(f"plugin host is not ready (state={state})", returncode=returncode)
        if proc.poll() is not None:
            raise HostCrashed("plugin host process has exited", returncode=proc.returncode)
        return proc

    def _raise_remote(self, error: Any, capability: str) -> None:
        payload = error if isinstance(error, dict) else {}
        code = payload.get("code")
        message = auth.redact(
            str(payload.get("message") or "plugin call failed"), self._current_token(),
        )
        if code == protocol.CAPABILITY_DENIED:
            raise CapabilityDenied(capability, message)
        failure = HostError(f"{message} (code {code})" if code is not None else message)
        failure.code = code
        failure.data = payload.get("data")
        raise failure

    # -- spawn / retire --------------------------------------------------------------------

    def _spawn(
        self, package: Path, capabilities: tuple[str, ...], plugin_name: str,
    ) -> dict[str, Any]:
        token = auth.generate_token()
        with self._state_lock:
            self._state = "starting"
            self._token = token
            self._exit_seen = False
            self._stopping = False
            self._protocol_failure = None
            self._last_returncode = None
        self._stderr_tail.clear()
        argv = [self._python, "-m", "atlas.plugins.isolation_host.worker"]
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self._cwd) if self._cwd is not None else None,
                env=self._child_env(token),
            )
        except (OSError, ValueError) as exc:
            with self._state_lock:
                self._state = "dead"
            raise HostStartError(
                f"cannot start the plugin host process: {type(exc).__name__}"
            ) from exc
        reader = threading.Thread(
            target=self._read_loop, args=(proc,),
            name="atlas-plugin-host-reader", daemon=True,
        )
        stderr_reader = threading.Thread(
            target=self._stderr_loop, args=(proc, token),
            name="atlas-plugin-host-stderr", daemon=True,
        )
        with self._state_lock:
            self._proc = proc
            self._reader_thread = reader
            self._stderr_thread = stderr_reader
        reader.start()
        stderr_reader.start()
        request_id = next(self._ids)
        handshake = HandshakeRequest(
            token=token,
            package_dir=str(package),
            capabilities=capabilities,
            protocol=PROTOCOL_VERSION,
            plugin_name=plugin_name,
        )
        deadline = time.monotonic() + self._start_timeout
        try:
            reply = self._exchange(
                request_id,
                make_request(request_id, "initialize", handshake.to_dict()),
                deadline,
                timeout=self._start_timeout,
                phase="initialize",
            )
            if "error" in reply:
                raise HostStartError(f"initialize was rejected: {self._describe_error(reply)}")
            result = HandshakeResult.from_dict(reply.get("result") or {})
        except HostStartError as exc:
            self._retire_process(state="dead")
            raise HostStartError(f"{exc}{self._tail_suffix()}") from exc
        except HostCrashed as exc:
            self._retire_process(state="dead")
            raise HostStartError(
                f"plugin host exited during initialize (code {exc.returncode}){self._tail_suffix()}"
            ) from exc
        except HostTimeout as exc:
            self._retire_process(state="dead")
            raise HostStartError(
                "plugin host did not initialize within "
                f"{self._start_timeout:g}s{self._tail_suffix()}"
            ) from exc
        except HostProtocolError as exc:
            self._retire_process(state="dead")
            raise HostStartError(
                f"plugin host broke the wire protocol: {exc}{self._tail_suffix()}"
            ) from exc
        except (TypeError, ValueError) as exc:
            self._retire_process(state="dead")
            raise HostStartError(f"invalid handshake result: {exc}{self._tail_suffix()}") from exc
        if not result.ok:
            self._retire_process(state="dead")
            raise HostStartError(
                f"plugin host refused to initialize: {result.error or 'unknown error'}"
            )
        if result.protocol != PROTOCOL_VERSION:
            self._retire_process(state="dead")
            raise HostStartError(
                f"plugin host speaks protocol {result.protocol}, expected {PROTOCOL_VERSION}"
            )
        with self._state_lock:
            self._granted = tuple(result.capabilities)
            self._plugin = result.plugin
            self._state = "ready"
        return result.to_dict()

    def _child_env(self, token: str) -> dict[str, str]:
        env = dict(os.environ)
        # Network egress is configured by the host, never inherited implicitly
        # from a developer shell. In particular an explicitly blank host value
        # means direct/no-proxy operation instead of falling through to a shell
        # proxy or CA bundle.
        network_keys = {
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
            "requests_ca_bundle", "curl_ca_bundle", "ssl_cert_file", "ssl_cert_dir",
            "git_ssl_cainfo", "node_extra_ca_certs",
        }
        for key in list(env):
            if key.casefold() in network_keys:
                env.pop(key, None)
        for key, value in self._env.items():
            normalized_key = str(key)
            if normalized_key.casefold() in network_keys:
                text_value = str(value).strip()
                if text_value:
                    env[normalized_key] = text_value
                continue
            env[normalized_key] = str(value)
        env[auth.TOKEN_ENV] = token
        prefix = str(_CORE_DIR)
        parts = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part]
        if prefix not in parts:
            parts.insert(0, prefix)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    def _force_stop(self) -> None:
        self._retire_process(state="dead")

    def _retire_process(self, *, state: str) -> None:
        with self._state_lock:
            self._stopping = True
            self._state = state
            proc = self._proc
        if proc is None:
            return
        self._terminate(proc)
        with self._state_lock:
            if proc.returncode is not None:
                self._last_returncode = proc.returncode
        self._join_threads()
        if proc.poll() is not None:
            self._close_streams(proc)
        with self._state_lock:
            if self._proc is proc:
                self._proc = None

    def _terminate(self, proc: subprocess.Popen[bytes]) -> None:
        # Some venv launchers re-exec the real interpreter as a child, so the
        # Popen pid alone may not be the process that runs the plugin. Enumerate
        # descendants before signalling and take the whole tree down.
        children = self._children_of(proc)
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError as exc:
                logger.warning("plugin host terminate failed: %s", type(exc).__name__)
        self._signal_pids(children, kill=False)
        exited = self._wait_for_exit(proc, self._shutdown_grace)
        children_gone = self._wait_pids_gone(children, self._shutdown_grace)
        if exited and children_gone:
            return
        try:
            proc.kill()
        except OSError as exc:
            logger.warning("plugin host kill failed: %s", type(exc).__name__)
        self._signal_pids(children, kill=True)
        if not self._wait_for_exit(proc, 1.0):
            logger.error("plugin host pid %s did not exit after kill", proc.pid)
        if not self._wait_pids_gone(children, 1.0):
            logger.error("plugin host descendant processes did not exit: %s", children)

    @staticmethod
    def _children_of(proc: subprocess.Popen[bytes]) -> list[int]:
        psutil = _psutil()
        if psutil is None:
            return []
        try:
            parent = psutil.Process(proc.pid)
            return [child.pid for child in parent.children(recursive=True)]
        except psutil.Error as exc:
            logger.debug("cannot enumerate plugin host children: %s", type(exc).__name__)
            return []

    @staticmethod
    def _signal_pids(pids: Sequence[int], *, kill: bool) -> None:
        psutil = _psutil()
        if psutil is None:
            return
        for pid in pids:
            try:
                process = psutil.Process(pid)
                if kill:
                    process.kill()
                else:
                    process.terminate()
            except psutil.Error as exc:
                logger.debug("could not signal pid %s: %s", pid, type(exc).__name__)

    @staticmethod
    def _wait_pids_gone(pids: Sequence[int], seconds: float) -> bool:
        psutil = _psutil()
        if psutil is None or not pids:
            return True
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not any(psutil.pid_exists(pid) for pid in pids):
                return True
            time.sleep(0.05)
        return not any(psutil.pid_exists(pid) for pid in pids)

    def _shutdown_gracefully(self, proc: subprocess.Popen[bytes]) -> None:
        acquired = self._request_lock.acquire(timeout=self._shutdown_grace)
        if not acquired:
            logger.warning("plugin host stop: a call is still in flight; terminating instead")
            return
        try:
            request_id = next(self._ids)
            deadline = time.monotonic() + self._shutdown_grace
            reply = self._exchange(
                request_id, make_request(request_id, "shutdown"), deadline,
                timeout=self._shutdown_grace, phase="shutdown",
            )
            logger.debug("plugin host acknowledged shutdown: %r", reply.get("result"))
        except HostError as exc:
            logger.warning("plugin host did not acknowledge shutdown: %s", exc)
        finally:
            self._request_lock.release()
        self._wait_for_exit(proc, self._shutdown_grace)

    @staticmethod
    def _wait_for_exit(proc: subprocess.Popen[bytes], seconds: float) -> bool:
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    def _join_threads(self) -> None:
        current = threading.current_thread()
        for thread in (self._reader_thread, self._stderr_thread):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=1.0)

    @staticmethod
    def _close_streams(proc: subprocess.Popen[bytes]) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except (OSError, ValueError) as exc:
                logger.debug("plugin host stream close failed: %s", type(exc).__name__)

    # -- channel ---------------------------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise HostCrashed(
                "plugin host is not running",
                returncode=proc.returncode if proc is not None else None,
            )
        frame = encode_message(message)
        with self._write_lock:
            try:
                proc.stdin.write(frame)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise HostCrashed(
                    f"plugin host stdin is closed: {type(exc).__name__}",
                    returncode=proc.poll(),
                ) from exc

    def _read_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            self._on_worker_exit(proc)
            return
        try:
            while True:
                raw = stream.readline()
                if raw == b"":
                    break
                if not raw.strip():
                    continue
                try:
                    message = decode_message(raw)
                except ProtocolError as exc:
                    with self._state_lock:
                        self._protocol_failure = str(exc)
                    logger.error(
                        "plugin host pid %s broke the wire protocol: %s", proc.pid, exc,
                    )
                    break
                if message is None:
                    continue
                self._deliver(proc, message)
        except (OSError, ValueError) as exc:
            with self._state_lock:
                self._protocol_failure = f"plugin host stdout read failed: {type(exc).__name__}"
            logger.warning(
                "plugin host pid %s: stdout read failed: %s", proc.pid, type(exc).__name__,
            )
        finally:
            self._on_worker_exit(proc)

    def _deliver(self, proc: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
        if self._proc is not proc:
            logger.debug("dropping a frame from a retired worker process")
            return
        if "method" in message:
            self._answer_worker_request(message)
            return
        request_id = message.get("id")
        with self._state_lock:
            waiter = self._waiters.get(request_id)
        if waiter is not None:
            waiter.put(message)
            return
        self._unmatched.append(message)
        logger.debug("cached an unmatched response id=%r", request_id)

    def _answer_worker_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method"))
        if request_id is None:
            logger.debug("ignoring worker notification %r", method)
            return
        reply = protocol.make_error(
            request_id, protocol.METHOD_NOT_FOUND, f"the parent does not serve {method!r}",
        )
        try:
            self._send(reply)
        except HostError as exc:
            logger.warning("could not answer a worker request: %s", exc)

    def _on_worker_exit(self, proc: subprocess.Popen[bytes]) -> None:
        returncode = proc.poll()
        if returncode is None:
            try:
                returncode = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                returncode = None
        with self._state_lock:
            if self._proc is not proc:
                return
            if self._exit_seen:
                return
            self._exit_seen = True
            self._last_returncode = returncode
            stopping = self._stopping
            waiters = list(self._waiters.values())
            if not stopping:
                self._crashes += 1
                if self._state in {"ready", "starting"}:
                    self._state = "crashed"
            elif self._state != "dead":
                self._state = "stopped"
        for waiter in waiters:
            waiter.put(_WORKER_EXIT)
        logger.info(
            "plugin host pid %s exited (code=%s, requested=%s)",
            proc.pid, returncode, stopping,
        )

    def _exit_error(self) -> HostError:
        with self._state_lock:
            protocol_failure = self._protocol_failure
            returncode = self._last_returncode
            token = self._token
        if protocol_failure:
            return HostProtocolError(auth.redact(protocol_failure, token))
        code = "" if returncode is None else f" (code {returncode})"
        return HostCrashed(
            f"plugin host exited while serving a request{code}", returncode=returncode,
        )

    def _describe_error(self, reply: dict[str, Any]) -> str:
        error = reply.get("error")
        if not isinstance(error, dict):
            return "unknown plugin-host error"
        code = error.get("code")
        message = auth.redact(
            str(error.get("message") or "plugin-host error"), self._current_token(),
        )
        return f"{message} (code {code})" if code is not None else message

    def _stderr_loop(self, proc: subprocess.Popen[bytes], token: str) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = stream.readline()
                if raw == b"":
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                if self._proc is not proc:
                    continue
                self._stderr_tail.append(auth.redact(line, token)[:_STDERR_LINE_CHARS])
        except (OSError, ValueError) as exc:
            logger.debug("plugin host stderr reader stopped: %s", type(exc).__name__)

    def _stderr_excerpt(self) -> str:
        with self._state_lock:
            lines = list(self._stderr_tail)
            token = self._token
        if not lines:
            return ""
        text = "\n".join(lines)
        if len(text) > _STDERR_EXCERPT_CHARS:
            text = text[-_STDERR_EXCERPT_CHARS:]
        return auth.redact(text, token)

    def _tail_suffix(self) -> str:
        excerpt = self._stderr_excerpt()
        return f"; worker stderr: {excerpt}" if excerpt else ""

    def _current_token(self) -> str:
        with self._state_lock:
            return self._token

    # -- introspection ---------------------------------------------------------------------

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc is not None else None

    @property
    def returncode(self) -> int | None:
        with self._state_lock:
            return self._last_returncode

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    @property
    def crashes(self) -> int:
        with self._state_lock:
            return self._crashes

    @property
    def restarts(self) -> int:
        with self._state_lock:
            return self._restarts

    def capabilities(self) -> list[str]:
        """Capabilities the worker reported as granted."""
        with self._state_lock:
            return list(self._granted)

    def is_alive(self) -> bool:
        """Whether the worker process is currently running."""
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _status_locked(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "returncode": self._last_returncode,
            "crashes": self._crashes,
            "restarts": self._restarts,
        }


__all__ = ["PluginHostManager"]
