"""The plugin host worker: a separate process that runs plugin Python.

Started by :class:`atlas.plugins.isolation_host.manager.PluginHostManager` as
``python -m atlas.plugins.isolation_host.worker``. stdin/stdout carry the
newline-delimited JSON-RPC channel described by
:mod:`atlas.plugins.isolation_host.protocol`; stderr carries diagnostics.

Startup order is the security contract:

1. read the channel token from ``ATLAS_PLUGIN_HOST_TOKEN`` (or ``--token-file``,
   which is consumed and deleted);
2. require ``initialize`` as the first request and compare its token in constant
   time — a mismatch answers ``HOST_UNAUTHORIZED`` and exits 3 *without* touching
   the plugin package;
3. load ``package_dir/plugin.py`` (or ``__init__.py``) and register only
   ``CAPABILITIES`` that the parent explicitly granted.

Every plugin failure derived from ``Exception`` becomes a JSON-RPC error frame
and the loop keeps serving. ``SystemExit`` and any other ``BaseException``
deliberately take the process down: the parent's crash isolation (bounded
restarts, no leaked process) is observable only if the child really dies.

File descriptors are rearranged before plugin code runs: the real stdout is
duplicated for the protocol and fd 1 is pointed at stderr, so a stray
``print()`` inside a plugin cannot corrupt the wire.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from atlas.plugins.isolation_host import auth, protocol
from atlas.plugins.isolation_host.protocol import (
    CAPABILITY_DENIED,
    CAPABILITY_FAILED,
    HOST_UNAUTHORIZED,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    HandshakeRequest,
    HandshakeResult,
    MalformedMessage,
    MessageTooLarge,
    ProtocolError,
    decode_message,
    encode_message,
    make_error,
    make_result,
)

logger = logging.getLogger("atlas.plugins.isolation_host.worker")

EXIT_OK = 0
EXIT_PROTOCOL = 2
EXIT_UNAUTHORIZED = 3
EXIT_LOAD_FAILED = 4

#: Plugin code may raise anything derived from ``Exception``; each such failure is
#: reported as a JSON-RPC error frame instead of killing the worker. Naming the
#: tuple documents the exact boundary: anything outside it (``SystemExit``,
#: ``KeyboardInterrupt``, a hard ``os._exit``) deliberately takes the worker down
#: so the parent's crash isolation stays observable.
_PLUGIN_FAILURES: tuple[type[BaseException], ...] = (Exception,)

#: Remote error text and stderr diagnostics are truncated; a plugin exception
#: message must never be able to blow past the frame limit or flood the log.
_MAX_TEXT = 1000


def _shorten(value: Any, limit: int = _MAX_TEXT) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


class HostWorker:
    """Serve one plugin package over the line-delimited JSON-RPC channel."""

    def __init__(self, *, token: str, writer: Any) -> None:
        self._token = token
        self._writer = writer
        self._capabilities: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._package_dir: Path | None = None
        self._plugin_name = ""

    def serve(self, stdin: Any) -> int:
        """Run the frame loop; return the process exit code."""
        handshake_done = False
        while True:
            raw = stdin.readline()
            if raw == b"":
                logger.info("stdin closed; worker exiting")
                break
            message = None
            try:
                message = decode_message(raw)
            except MessageTooLarge as exc:
                self._send_error(None, PARSE_ERROR, f"message too large: {_shorten(exc)}")
                if not handshake_done:
                    return EXIT_PROTOCOL
            except MalformedMessage as exc:
                self._send_error(None, PARSE_ERROR, f"malformed message: {_shorten(exc)}")
                if not handshake_done:
                    return EXIT_PROTOCOL
            if message is None:
                continue
            if "method" not in message:
                if not handshake_done:
                    self._send_error(
                        message.get("id"), INVALID_REQUEST,
                        "the first message must be an initialize request",
                    )
                    return EXIT_PROTOCOL
                logger.debug("ignoring an unexpected response frame id=%r", message.get("id"))
                continue
            method = message.get("method")
            request_id = message.get("id")
            if not handshake_done:
                if method != "initialize":
                    self._send_error(
                        request_id, INVALID_REQUEST, "the first request must be initialize",
                    )
                    return EXIT_PROTOCOL
                outcome = self._initialize(request_id, message.get("params"))
                if outcome != EXIT_OK:
                    return outcome
                handshake_done = True
                continue
            if request_id is None:
                if method == "shutdown":
                    logger.info("shutdown notification received; worker exiting")
                    return EXIT_OK
                logger.warning("ignoring notification %r", method)
                continue
            outcome = self._dispatch(request_id, method, message.get("params"))
            if outcome is not None:
                return outcome
        return EXIT_OK if handshake_done else EXIT_PROTOCOL

    # -- handshake -------------------------------------------------------------------------

    def _initialize(self, request_id: Any, params: Any) -> int:
        if not isinstance(params, dict):
            self._send_error(request_id, INVALID_PARAMS, "initialize params must be an object")
            return EXIT_PROTOCOL
        try:
            request = HandshakeRequest.from_dict(params)
        except (TypeError, ValueError) as exc:
            self._send_error(request_id, INVALID_PARAMS, f"invalid handshake: {_shorten(exc)}")
            return EXIT_PROTOCOL
        if not auth.constant_time_equal(self._token, request.token):
            logger.error("rejected initialize: the host token does not match")
            self._send_error(request_id, HOST_UNAUTHORIZED, "plugin host token rejected")
            return EXIT_UNAUTHORIZED
        if request.protocol != PROTOCOL_VERSION:
            self._send_error(
                request_id, INVALID_PARAMS,
                f"unsupported protocol version {request.protocol}; "
                f"worker speaks {PROTOCOL_VERSION}",
            )
            return EXIT_PROTOCOL
        package_dir = Path(request.package_dir)
        if not package_dir.is_dir():
            self._send_error(
                request_id, CAPABILITY_FAILED, "plugin package directory does not exist",
            )
            return EXIT_LOAD_FAILED
        try:
            declared = self._load_plugin(package_dir)
        except _PLUGIN_FAILURES as exc:
            logger.exception("plugin entry failed to load")
            self._send_error(
                request_id, CAPABILITY_FAILED,
                f"plugin load failed: {type(exc).__name__}: {_shorten(exc)}",
            )
            return EXIT_LOAD_FAILED
        granted = set(request.capabilities)
        selected: dict[str, Callable[[dict[str, Any]], Any]] = {}
        for name in sorted(declared):
            if name not in granted:
                continue
            handler = declared[name]
            if not callable(handler):
                self._send_error(
                    request_id, CAPABILITY_FAILED, f"capability {name!r} is not callable",
                )
                return EXIT_LOAD_FAILED
            selected[name] = handler
        self._capabilities = selected
        self._package_dir = package_dir
        self._plugin_name = request.plugin_name or package_dir.name
        result = HandshakeResult(
            ok=True,
            protocol=PROTOCOL_VERSION,
            plugin=self._plugin_name,
            capabilities=tuple(selected),
            error=None,
        )
        self._send_result(request_id, result.to_dict())
        logger.info(
            "plugin %r ready in pid %s (granted: %s)",
            self._plugin_name, os.getpid(), ", ".join(selected) or "none",
        )
        return EXIT_OK

    def _load_plugin(self, package_dir: Path) -> dict[str, Any]:
        """Import the package entry file; return the raw ``CAPABILITIES`` mapping."""
        entry = package_dir / "plugin.py"
        package_style = False
        if not entry.is_file():
            entry = package_dir / "__init__.py"
            package_style = True
        if not entry.is_file():
            raise FileNotFoundError(
                "neither plugin.py nor __init__.py exists in the package"
            )
        digest = hashlib.sha256(str(package_dir).encode("utf-8")).hexdigest()[:16]
        module_name = f"_atlas_host_plugin_{digest}"
        search_locations = [str(package_dir)] if package_style else None
        spec = importlib.util.spec_from_file_location(
            module_name, entry, submodule_search_locations=search_locations,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot build an import spec for {entry.name}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        sys.path.insert(0, str(package_dir))
        try:
            spec.loader.exec_module(module)
        except _PLUGIN_FAILURES:
            sys.modules.pop(module_name, None)
            raise
        declared = getattr(module, "CAPABILITIES", None)
        if not isinstance(declared, dict):
            raise ValueError("plugin must define CAPABILITIES as a dict of name -> callable")
        for name in declared:
            if not protocol.is_valid_capability_name(name):
                raise ValueError(f"invalid capability name in CAPABILITIES: {name!r}")
        return declared

    # -- request handling ------------------------------------------------------------------

    def _dispatch(self, request_id: Any, method: Any, params: Any) -> int | None:
        if method == "ping":
            self._send_result(
                request_id,
                {"pong": True, "pid": os.getpid(), "protocol": PROTOCOL_VERSION},
            )
            return None
        if method == "shutdown":
            self._send_result(request_id, {"ok": True})
            return EXIT_OK
        if method != "invoke":
            self._send_error(request_id, METHOD_NOT_FOUND, f"unknown method {_shorten(method)!r}")
            return None
        if not isinstance(params, dict):
            self._send_error(request_id, INVALID_PARAMS, "invoke params must be an object")
            return None
        capability = params.get("capability")
        payload = params.get("payload", {})
        if not isinstance(capability, str) or not capability:
            self._send_error(request_id, INVALID_PARAMS, "invoke requires a capability name")
            return None
        if not isinstance(payload, dict):
            self._send_error(request_id, INVALID_PARAMS, "invoke payload must be an object")
            return None
        handler = self._capabilities.get(capability)
        if handler is None:
            self._send_error(
                request_id, CAPABILITY_DENIED, f"capability {capability!r} is not granted",
            )
            return None
        try:
            result = handler(payload)
        except _PLUGIN_FAILURES as exc:
            logger.warning(
                "capability %s raised %s: %s", capability, type(exc).__name__, _shorten(exc),
                exc_info=True,
            )
            self._send_error(
                request_id, CAPABILITY_FAILED,
                f"{type(exc).__name__}: {_shorten(exc)}",
            )
            return None
        self._send_result(request_id, result)
        return None

    # -- framing ---------------------------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> bool:
        try:
            frame = encode_message(message)
        except ProtocolError as exc:
            logger.error("cannot encode a frame: %s", _shorten(exc))
            return False
        try:
            self._writer.write(frame)
            self._writer.flush()
        except (OSError, ValueError) as exc:
            logger.error("cannot write a frame: %s", type(exc).__name__)
            return False
        return True

    def _send_result(self, request_id: Any, result: Any) -> bool:
        try:
            frame = make_result(request_id, result)
            if self._send(frame):
                return True
        except (TypeError, ValueError) as exc:
            logger.warning("result for %r cannot form a frame: %s", request_id, _shorten(exc))
        return self._send(
            make_error(request_id, CAPABILITY_FAILED, "capability result is not JSON serializable")
        )

    def _send_error(self, request_id: Any, code: int, message: str) -> bool:
        try:
            return self._send(make_error(request_id, code, _shorten(message)))
        except (TypeError, ValueError) as exc:
            logger.error("cannot form an error frame: %s", _shorten(exc))
            return False


def _claim_stdout() -> Any:
    """Duplicate the protocol pipe and point fd 1 at stderr.

    Returns the binary stream the protocol writes to. Any diagnostic written to
    ``sys.stdout`` or raw fd 1 afterwards lands on stderr instead.
    """
    stdout = sys.stdout
    if stdout is None:
        raise OSError("stdout is not available")
    # Flush anything already buffered BEFORE the pipe is handed to the protocol.
    stdout.flush()
    protocol_fd = os.dup(stdout.fileno())
    os.dup2(sys.stderr.fileno(), stdout.fileno())
    sys.stdout = sys.stderr
    return os.fdopen(protocol_fd, "wb", buffering=0)


def _read_token(token_file: Path | None) -> str:
    if token_file is not None:
        token = auth.TokenFile.consume(token_file)
    else:
        token = os.environ.get(auth.TOKEN_ENV, "")
    # The plugin must not be able to read the channel credential afterwards.
    os.environ.pop(auth.TOKEN_ENV, None)
    return token


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``python -m atlas.plugins.isolation_host.worker``."""
    parser = argparse.ArgumentParser(prog="atlas-plugin-host-worker", add_help=True)
    parser.add_argument("--token-file", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s",
    )
    try:
        token = _read_token(args.token_file)
    except (OSError, ValueError, auth.TokenFileError) as exc:
        logger.error("cannot read the host token: %s", type(exc).__name__)
        return EXIT_UNAUTHORIZED
    try:
        writer = _claim_stdout()
    except (OSError, ValueError, AttributeError) as exc:
        logger.error("cannot isolate the protocol stream: %s", type(exc).__name__)
        return EXIT_PROTOCOL
    worker = HostWorker(token=token, writer=writer)
    try:
        return worker.serve(sys.stdin.buffer)
    finally:
        try:
            writer.close()
        except OSError as exc:
            logger.debug("protocol stream close failed: %s", type(exc).__name__)


if __name__ == "__main__":
    sys.exit(main())
