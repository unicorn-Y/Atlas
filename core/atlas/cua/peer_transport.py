"""Local helper transport with kernel-backed peer validation (scaffolding).

ZCode's CUA broker verifies the helper's *transport* peer identity, not a
caller-supplied claim: on macOS it uses ``getpeereid`` plus ``LOCAL_PEERPID``,
on Linux it reads ``SO_PEERCRED``, and on Windows the production transport is a
named pipe whose client pid comes from ``GetNamedPipeClientProcessId``.

Atlas does not ship a signed helper binary yet, so this module deliberately
stops at the transport boundary:

* :func:`read_socket_peer_credentials` returns only kernel-reported credentials
  (uid/gid/pid).  It never guesses or self-reports a pid.
* :func:`collect_broker_peer` refuses to build a :class:`BrokerPeer` unless the
  kernel identity is verified *and* the launcher was signature-verified by the
  helper lifecycle.  ``launcher_verified`` is therefore always a caller argument
  that the lifecycle owns -- this module never invents it.
* :class:`BrokerSocketServer` is a real AF_UNIX message server with length
  framing and one-time token verification.  It refuses to start on platforms
  where peer credentials cannot be read, instead of degrading to an unauthenticated
  loopback socket.

The Windows named-pipe path is implemented in
:class:`WindowsNamedPipeTransport` / :class:`BrokerPipeServer`.  The transport
can be injected (tests, Electron-owned pipe, or a different Windows IPC
implementation); the real transport takes the client pid from
``GetNamedPipeClientProcessId`` on every connection and fails closed when that
call is unavailable.  No code path falls back to a caller-supplied pid.
"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .broker import BrokerAuthError, BrokerPeer, HelperBroker
from .errors import CUA_BROKER_UNAUTHORIZED, CUA_BROKER_UNAVAILABLE, CuaError

MAX_MESSAGE_BYTES = 64 * 1024
MAX_PROCESS_DEPTH = 32
DEFAULT_SOCKET_TIMEOUT_SECONDS = 5.0
NAMED_PIPE_PEER_SOURCE = "GetNamedPipeClientProcessId"
DEFAULT_PIPE_POLL_SECONDS = 0.1

# macOS <sys/un.h>: LOCAL_PEERPID = 0x002 on the SOL_LOCAL level.
_MACOS_SOL_LOCAL = 0
_MACOS_LOCAL_PEERPID = 0x002


class PeerTransportError(CuaError):
    """Transport setup or peer validation failed closed."""


@dataclass(frozen=True)
class SocketPeerCredentials:
    """Kernel-reported identity of one connected local socket peer."""

    pid: int
    uid: int | str | None
    gid: int | None
    source: str

    @property
    def verified(self) -> bool:
        return self.pid > 0 and self.source in {
            "SO_PEERCRED", "LOCAL_PEERPID", "getpeereid", NAMED_PIPE_PEER_SOURCE,
        }

    def as_dict(self) -> dict[str, Any]:
        return {"pid": self.pid, "uid": self.uid, "gid": self.gid,
                "source": self.source, "verified": self.verified}


def _linux_socket_peer_credentials(sock: socket.socket) -> SocketPeerCredentials | None:
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except OSError:
        return None
    if pid <= 0:
        return None
    return SocketPeerCredentials(pid=int(pid), uid=int(uid), gid=int(gid), source="SO_PEERCRED")


def _macos_socket_peer_credentials(sock: socket.socket) -> SocketPeerCredentials | None:
    uid = gid = None
    getpeereid = getattr(sock, "getpeereid", None)
    if callable(getpeereid):
        try:
            uid, gid = getpeereid()
        except OSError:
            uid = gid = None
    pid = 0
    try:
        raw = sock.getsockopt(_MACOS_SOL_LOCAL, _MACOS_LOCAL_PEERPID, struct.calcsize("i"))
        pid = struct.unpack("i", raw)[0]
    except OSError:
        pid = 0
    if uid is None and pid <= 0:
        return None
    return SocketPeerCredentials(
        pid=int(pid), uid=int(uid) if uid is not None else None,
        gid=int(gid) if gid is not None else None,
        source="LOCAL_PEERPID" if pid > 0 else "getpeereid",
    )


def read_socket_peer_credentials(sock: socket.socket) -> SocketPeerCredentials | None:
    """Read kernel peer credentials from a connected local socket.

    Returns ``None`` when the platform (or an unsupported socket family) cannot
    provide a trustworthy identity.  Callers must fail closed on ``None``.
    """
    family = getattr(sock, "family", None)
    if family not in {getattr(socket, "AF_UNIX", object()), getattr(socket, "AF_LOCAL", object())}:
        return None
    try:
        if sys.platform.startswith("linux"):
            return _linux_socket_peer_credentials(sock)
        if sys.platform == "darwin":
            return _macos_socket_peer_credentials(sock)
    except (OSError, struct.error, ValueError):
        return None
    return None


def peer_validation_supported() -> bool:
    """True when this platform can read kernel socket peer credentials."""
    return sys.platform.startswith("linux") or sys.platform == "darwin"


def read_named_pipe_client_pid(handle: int) -> int | None:
    """Windows ``GetNamedPipeClientProcessId``; None when unavailable/unsupported."""
    if not sys.platform.startswith("win") or not handle:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        get_pid = kernel32.GetNamedPipeClientProcessId
        get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        get_pid.restype = ctypes.c_int
        pid = ctypes.c_ulong(0)
        if not get_pid(ctypes.c_void_p(handle), ctypes.byref(pid)):
            return None
        return int(pid.value) if pid.value > 0 else None
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):  # type: ignore[attr-defined]
        return None


def _psutil_parent_map() -> dict[int, int] | None:
    try:
        import psutil
    except ImportError:
        return None
    parents: dict[int, int] = {}
    try:
        for process in psutil.process_iter(["pid", "ppid"]):
            info = process.info
            pid = int(info.get("pid") or 0)
            ppid = int(info.get("ppid") or 0)
            if pid > 0 and ppid > 0:
                parents[pid] = ppid
    except (psutil.Error, OSError, ValueError, TypeError):
        return None
    return parents


def is_process_descendant(
    pid: int,
    ancestor_pid: int,
    *,
    parent_of: Mapping[int, int] | Callable[[int], int | None] | None = None,
) -> bool:
    """Walk the parent chain from ``pid`` to ``ancestor_pid`` with a cycle guard."""
    try:
        current = int(pid)
        ancestor = int(ancestor_pid)
    except (TypeError, ValueError):
        return False
    if current <= 0 or ancestor <= 0:
        return False
    if current == ancestor:
        return True
    lookup: Callable[[int], int | None]
    if callable(parent_of):
        lookup = parent_of
    elif isinstance(parent_of, Mapping):
        lookup = lambda item: parent_of.get(item)
    else:
        table = _psutil_parent_map()
        if table is None:
            return False
        lookup = lambda item: table.get(item)
    seen: set[int] = set()
    while current > 0 and current not in seen and len(seen) < MAX_PROCESS_DEPTH:
        seen.add(current)
        parent = lookup(current)
        if parent is None or parent <= 0:
            return False
        if parent == ancestor:
            return True
        current = int(parent)
    return False


def collect_broker_peer(
    credentials: SocketPeerCredentials | None,
    *,
    launcher_pid: int,
    launcher_identity: str,
    launcher_verified: bool,
    helper_id: str | None = None,
    parent_of: Mapping[int, int] | Callable[[int], int | None] | None = None,
) -> BrokerPeer:
    """Build verified broker evidence or raise :class:`PeerTransportError`.

    ``launcher_verified`` must come from the helper lifecycle's signature/hash
    verification.  Passing a raw transport socket here without kernel
    credentials fails closed.
    """
    if credentials is None or not credentials.verified:
        raise PeerTransportError(
            CUA_BROKER_UNAUTHORIZED,
            "The helper transport did not provide kernel-verified peer credentials.",
        )
    if not launcher_verified:
        raise PeerTransportError(
            CUA_BROKER_UNAUTHORIZED,
            "The launcher executable has not been signature/hash verified.",
        )
    identity = str(launcher_identity or "").strip()
    if not identity:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "A launcher identity is required.")
    try:
        launcher = int(launcher_pid)
    except (TypeError, ValueError) as exc:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "A launcher pid is required.") from exc
    if launcher <= 0:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "A positive launcher pid is required.")
    in_tree = is_process_descendant(credentials.pid, launcher, parent_of=parent_of)
    if not in_tree:
        raise PeerTransportError(
            CUA_BROKER_UNAUTHORIZED,
            "The helper peer is not inside the verified launcher process tree.",
        )
    return BrokerPeer(
        pid=credentials.pid,
        launcher_pid=launcher,
        launcher_identity=identity,
        launcher_verified=True,
        in_launcher_tree=True,
        uid=credentials.uid,
        helper_id=helper_id,
    )


# ---------------------------------------------------------------------------
# Length-framed JSON protocol
# ---------------------------------------------------------------------------
def encode_broker_message(payload: Mapping[str, Any], *, max_bytes: int = MAX_MESSAGE_BYTES) -> bytes:
    body = json.dumps(dict(payload), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if not body or len(body) > max_bytes:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker message exceeds the size limit.")
    return struct.pack(">I", len(body)) + body


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    return _recv_exact_from(sock.recv, size)


def _recv_exact_from(recv: Callable[[int], bytes], size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = recv(remaining)
        if not chunk:
            raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker connection closed mid-message.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def decode_broker_message(sock: socket.socket, *, max_bytes: int = MAX_MESSAGE_BYTES) -> dict[str, Any]:
    return decode_broker_message_from(sock.recv, max_bytes=max_bytes)


def decode_broker_message_from(
    recv: Callable[[int], bytes], *, max_bytes: int = MAX_MESSAGE_BYTES,
) -> dict[str, Any]:
    header = _recv_exact_from(recv, 4)
    (length,) = struct.unpack(">I", header)
    if length <= 0 or length > max_bytes:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker message length is invalid.")
    body = _recv_exact_from(recv, length)
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker message is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker message must be an object.")
    return parsed


def send_broker_message(sock: socket.socket, payload: Mapping[str, Any]) -> None:
    sock.sendall(encode_broker_message(payload))


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
def default_broker_socket_path() -> Path:
    """Short per-user AF_UNIX path (macOS/Linux cap around 104 bytes)."""
    user = str(os.getuid()) if hasattr(os, "getuid") else str(os.environ.get("USERNAME") or "user")
    safe = "".join(character for character in user if character.isalnum() or character in "-_")[:24] or "user"
    return Path(tempfile.gettempdir()) / f"atlas-cua-{safe}.sock"


class BrokerSocketServer:
    """Minimal one-request-per-connection broker server for the helper scaffold.

    The handler receives ``(request, peer)`` and returns a JSON-serializable
    response.  Any authentication or framing failure closes the connection with
    a fail-closed error payload; the server never crashes on bad input.
    """

    def __init__(
        self,
        broker: HelperBroker,
        *,
        helper_id: str,
        launcher_pid: int,
        launcher_identity: str,
        launcher_verified: bool,
        socket_path: Path | None = None,
        handler: Callable[[dict[str, Any], BrokerPeer], Mapping[str, Any]] | None = None,
        parent_of: Mapping[int, int] | Callable[[int], int | None] | None = None,
        timeout: float = DEFAULT_SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        if not peer_validation_supported():
            raise PeerTransportError(
                CUA_BROKER_UNAVAILABLE,
                f"Kernel peer credentials are unavailable on {sys.platform}; refusing an unauthenticated broker socket.",
            )
        self.broker = broker
        self.helper_id = str(helper_id or "").strip()
        if not self.helper_id:
            raise PeerTransportError(CUA_BROKER_UNAVAILABLE, "A helper id is required.")
        self.launcher_pid = int(launcher_pid)
        self.launcher_identity = str(launcher_identity or "").strip()
        self.launcher_verified = bool(launcher_verified)
        self.socket_path = Path(socket_path or default_broker_socket_path())
        self.handler = handler or (lambda request, peer: {"ok": True, "helper_id": self.helper_id})
        self.parent_of = parent_of
        self.timeout = max(0.5, float(timeout))
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._requests = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise PeerTransportError(
                    CUA_BROKER_UNAVAILABLE, f"Could not clear the broker socket: {exc}"
                ) from exc
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(self.socket_path))
                try:
                    os.chmod(self.socket_path, 0o600)
                except OSError:
                    pass
                server.listen(8)
                server.settimeout(0.5)
            except OSError as exc:
                server.close()
                raise PeerTransportError(
                    CUA_BROKER_UNAVAILABLE, f"Could not bind the broker socket: {exc}"
                ) from exc
            self._server = server
            self._stop.clear()
            self._thread = threading.Thread(target=self._serve, name="atlas-cua-broker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            server, self._server = self._server, None
            thread = self._thread
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        try:
            self.socket_path.unlink()
        except (FileNotFoundError, OSError):
            pass

    def status(self) -> dict[str, Any]:
        return {
            "transport": "af-unix",
            "running": self.running,
            "socket": str(self.socket_path),
            "peer_validation": "kernel",
            "requests": self._requests,
        }

    def _serve(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                return
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self._handle_connection(connection)
            finally:
                try:
                    connection.close()
                except OSError:
                    pass

    def _handle_connection(self, connection: socket.socket) -> None:
        connection.settimeout(self.timeout)
        response: dict[str, Any]
        try:
            request = decode_broker_message(connection)
            credentials = read_socket_peer_credentials(connection)
            peer = collect_broker_peer(
                credentials,
                launcher_pid=self.launcher_pid,
                launcher_identity=self.launcher_identity,
                launcher_verified=self.launcher_verified,
                helper_id=self.helper_id,
                parent_of=self.parent_of,
            )
            token = str(request.get("token") or "")
            if not token:
                raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker request has no token.")
            session_id = request.get("session_id")
            scope = request.get("scope")
            generation = request.get("generation")
            verified = self.broker.verify(
                token,
                helper_id=self.helper_id,
                peer=peer,
                session_id=str(session_id) if session_id is not None else None,
                scope=str(scope) if scope is not None else None,
                generation=int(generation) if generation is not None else None,
            )
            payload = request.get("payload")
            response = dict(self.handler(
                {"request": request, "token": verified.as_dict(), "payload": payload},
                peer,
            ))
            response.setdefault("ok", True)
            self._requests += 1
        except BrokerAuthError as exc:
            response = {"ok": False, "code": exc.code, "error": exc.message}
        except PeerTransportError as exc:
            response = {"ok": False, "code": exc.code, "error": exc.message}
        except (ValueError, TypeError, KeyError) as exc:
            response = {"ok": False, "code": CUA_BROKER_UNAUTHORIZED,
                        "error": f"Broker request is invalid: {exc}"}
        try:
            send_broker_message(connection, response)
        except (OSError, PeerTransportError):
            pass


class BrokerSocketClient:
    """Test/support client for :class:`BrokerSocketServer`."""

    def __init__(self, socket_path: Path, *, timeout: float = DEFAULT_SOCKET_TIMEOUT_SECONDS) -> None:
        self.socket_path = Path(socket_path)
        self.timeout = timeout

    def request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        try:
            connection.connect(str(self.socket_path))
            send_broker_message(connection, payload)
            return decode_broker_message(connection)
        finally:
            try:
                connection.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Windows named-pipe transport
# ---------------------------------------------------------------------------
def default_broker_pipe_name() -> str:
    """Per-user local named pipe; ``PIPE_REJECT_REMOTE_CLIENTS`` is always set."""
    user = str(os.environ.get("USERNAME") or os.environ.get("USER") or "user")
    safe = "".join(character for character in user if character.isalnum() or character in "-_")[:24] or "user"
    return f"\\\\.\\pipe\\atlas-cua-{safe}"


def named_pipe_supported() -> bool:
    """True on Windows, where the kernel exposes the client process id."""
    return sys.platform.startswith("win")


class WindowsNamedPipeConnection:
    """One connected named-pipe instance with a kernel-reported client pid."""

    def __init__(self, handle: int, *, kernel32: Any, timeout: float) -> None:
        self._handle = int(handle)
        self._kernel32 = kernel32
        self._closed = False
        self.timeout = max(0.1, float(timeout))

    @property
    def handle(self) -> int:
        return self._handle

    def client_pid(self) -> int | None:
        return read_named_pipe_client_pid(self._handle)

    def _available(self) -> int:
        import ctypes

        available = ctypes.c_ulong(0)
        ok = self._kernel32.PeekNamedPipe(
            ctypes.c_void_p(self._handle), None, 0, None, ctypes.byref(available), None,
        )
        if not ok:
            return -1
        return int(available.value)

    def recv(self, size: int) -> bytes:
        import ctypes

        remaining = max(0, int(size))
        deadline = time.monotonic() + self.timeout
        chunks: list[bytes] = []
        while remaining > 0 and not self._closed:
            try:
                available = self._available()
            except (OSError, ValueError):
                return b""
            if available < 0:
                return b""
            if available:
                chunk_size = min(remaining, available)
                buffer = ctypes.create_string_buffer(chunk_size)
                read = ctypes.c_ulong(0)
                ok = self._kernel32.ReadFile(
                    ctypes.c_void_p(self._handle), buffer, chunk_size,
                    ctypes.byref(read), None,
                )
                if not ok or read.value <= 0:
                    return b""
                chunk = buffer.raw[: int(read.value)]
                chunks.append(chunk)
                remaining -= len(chunk)
                deadline = time.monotonic() + self.timeout
                continue
            if time.monotonic() >= deadline:
                return b""
            time.sleep(0.01)
        return b"".join(chunks)

    def sendall(self, data: bytes) -> None:
        import ctypes

        payload = bytes(data)
        offset = 0
        while offset < len(payload):
            chunk = payload[offset: offset + 64 * 1024]
            buffer = ctypes.create_string_buffer(chunk, len(chunk))
            written = ctypes.c_ulong(0)
            ok = self._kernel32.WriteFile(
                ctypes.c_void_p(self._handle), buffer, len(chunk),
                ctypes.byref(written), None,
            )
            if not ok or written.value <= 0:
                raise OSError(f"named-pipe WriteFile failed ({ctypes.get_last_error()})")
            offset += int(written.value)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            # Flush before disconnect: Windows discards buffered outbound bytes
            # from a connection that is disconnected immediately after WriteFile.
            self._kernel32.FlushFileBuffers(ctypes.c_void_p(self._handle))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            self._kernel32.DisconnectNamedPipe(ctypes.c_void_p(self._handle))
        except (OSError, ValueError):
            pass
        try:
            self._kernel32.CloseHandle(ctypes.c_void_p(self._handle))
        except (OSError, ValueError):
            pass


class WindowsNamedPipeTransport:
    """Real Windows named-pipe listener.

    One instance is created per accepted client; ``accept`` returns connected
    :class:`WindowsNamedPipeConnection` objects from a bounded queue.  The
    transport only advertises ``GetNamedPipeClientProcessId`` evidence -- if
    that call fails the broker server refuses the request.
    """

    def __init__(
        self,
        pipe_name: str | None = None,
        *,
        max_instances: int = 8,
        timeout: float = DEFAULT_SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        if not named_pipe_supported():
            raise PeerTransportError(
                CUA_BROKER_UNAVAILABLE,
                f"Windows named pipes are unavailable on {sys.platform}.",
            )
        import ctypes

        self._ctypes = ctypes
        self.pipe_name = str(pipe_name or default_broker_pipe_name())
        self.max_instances = max(1, min(64, int(max_instances)))
        self.timeout = max(0.1, float(timeout))
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        self._configure_kernel32()
        self._queue: Any = __import__("queue").Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connections = 0

    def _configure_kernel32(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = self._kernel32

        kernel32.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        ]
        kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
        kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        kernel32.ConnectNamedPipe.restype = wintypes.BOOL
        kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        kernel32.PeekNamedPipe.restype = wintypes.BOOL
        kernel32.ReadFile.argtypes = [
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.WriteFile.argtypes = [
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        kernel32.WriteFile.restype = wintypes.BOOL
        kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        kernel32.FlushFileBuffers.restype = wintypes.BOOL
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="atlas-cua-pipe", daemon=True)
        self._thread.start()

    def accept(self, timeout: float | None = None) -> WindowsNamedPipeConnection | None:
        try:
            return self._queue.get(timeout=max(0.0, float(timeout if timeout is not None else self.timeout)))
        except Exception:  # queue.Empty without importing it at module scope
            return None

    def stop(self) -> None:
        self._stop.set()
        self._poke()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None
        while True:
            try:
                connection = self._queue.get_nowait()
            except Exception:
                break
            try:
                connection.close()
            except (OSError, ValueError):
                pass

    def status(self) -> dict[str, Any]:
        return {
            "transport": "named-pipe",
            "pipe": self.pipe_name,
            "running": self.running,
            "peer_validation": NAMED_PIPE_PEER_SOURCE,
            "connections": self._connections,
        }

    def _poke(self) -> None:
        """Connect and immediately close a dummy client to unblock ConnectNamedPipe."""
        import ctypes
        from ctypes import wintypes

        handle = None
        try:
            handle = self._kernel32.CreateFileW(
                self.pipe_name, 0xC0000000, 0, None, 3, 0, None,
            )
        except (OSError, ValueError):
            handle = None
        if handle is not None:
            invalid = ctypes.c_void_p(-1).value
            if handle not in (None, invalid):
                try:
                    self._kernel32.CloseHandle(wintypes.HANDLE(handle))
                except (OSError, ValueError):
                    pass

    def _create_instance(self) -> int | None:
        import ctypes
        from ctypes import wintypes

        # PIPE_ACCESS_DUPLEX | FILE_FLAG_WRITE_THROUGH = 0x3 | 0x80000000;
        # PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS.
        handle = self._kernel32.CreateNamedPipeW(
            self.pipe_name, 0x80000003, 0x00000008, self.max_instances,
            64 * 1024, 64 * 1024, 0, None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle in (None, invalid, 0):
            return None
        return int(handle)

    def _serve(self) -> None:
        import ctypes

        while not self._stop.is_set():
            handle = self._create_instance()
            if handle is None:
                if self._stop.is_set():
                    return
                time.sleep(0.1)
                continue
            connected = False
            try:
                connected = bool(self._kernel32.ConnectNamedPipe(
                    ctypes.c_void_p(handle), None,
                ))
                if not connected:
                    error = ctypes.get_last_error()
                    connected = error == 535  # ERROR_PIPE_CONNECTED
            except (OSError, ValueError):
                connected = False
            if self._stop.is_set() or not connected:
                try:
                    self._kernel32.DisconnectNamedPipe(ctypes.c_void_p(handle))
                except (OSError, ValueError):
                    pass
                try:
                    self._kernel32.CloseHandle(ctypes.c_void_p(handle))
                except (OSError, ValueError):
                    pass
                continue
            self._connections += 1
            self._queue.put(WindowsNamedPipeConnection(
                handle, kernel32=self._kernel32, timeout=self.timeout,
            ))


class BrokerPipeServer:
    """Named-pipe broker server with an injectable transport.

    ``transport_factory`` returns an object implementing ``start()``,
    ``accept(timeout)``, ``stop()`` and ``status()``; ``accept`` returns a
    connection with ``recv(size)``, ``sendall(bytes)``, ``close()`` and either
    ``client_pid()`` or a kernel ``handle``.  The default factory creates a real
    :class:`WindowsNamedPipeTransport`; tests inject an in-memory transport but
    still exercise the same peer/token/refusal path.
    """

    def __init__(
        self,
        broker: HelperBroker,
        *,
        helper_id: str,
        launcher_pid: int,
        launcher_identity: str,
        launcher_verified: bool,
        pipe_name: str | None = None,
        transport_factory: Callable[[], Any] | None = None,
        client_pid_of: Callable[[Any], int | None] | None = None,
        handler: Callable[[dict[str, Any], BrokerPeer], Mapping[str, Any]] | None = None,
        parent_of: Mapping[int, int] | Callable[[int], int | None] | None = None,
        timeout: float = DEFAULT_SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        if transport_factory is None and not named_pipe_supported():
            raise PeerTransportError(
                CUA_BROKER_UNAVAILABLE,
                f"Windows named pipes are unavailable on {sys.platform}; refusing an unauthenticated broker pipe.",
            )
        self.broker = broker
        self.helper_id = str(helper_id or "").strip()
        if not self.helper_id:
            raise PeerTransportError(CUA_BROKER_UNAVAILABLE, "A helper id is required.")
        self.launcher_pid = int(launcher_pid)
        self.launcher_identity = str(launcher_identity or "").strip()
        self.launcher_verified = bool(launcher_verified)
        self.pipe_name = str(pipe_name or default_broker_pipe_name())
        self._transport_factory = transport_factory
        self._transport: Any | None = None
        self.client_pid_of = client_pid_of
        self.handler = handler or (lambda request, peer: {"ok": True, "helper_id": self.helper_id})
        self.parent_of = parent_of
        self.timeout = max(0.5, float(timeout))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._requests = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            transport = (
                self._transport_factory()
                if self._transport_factory is not None
                else WindowsNamedPipeTransport(self.pipe_name, timeout=self.timeout)
            )
            try:
                transport.start()
            except PeerTransportError:
                raise
            except Exception as exc:  # noqa: BLE001 - transport setup fails closed
                raise PeerTransportError(
                    CUA_BROKER_UNAVAILABLE, f"Could not start the broker named pipe: {exc}"
                ) from exc
            self._transport = transport
            self._stop.clear()
            self._thread = threading.Thread(target=self._serve, name="atlas-cua-pipe-broker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            transport, self._transport = self._transport, None
            thread = self._thread
        if transport is not None:
            try:
                transport.stop()
            except (OSError, RuntimeError, ValueError):
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None

    def status(self) -> dict[str, Any]:
        transport = self._transport
        details: dict[str, Any] = {}
        if transport is not None and hasattr(transport, "status"):
            try:
                details = dict(transport.status())
            except (OSError, RuntimeError, ValueError, TypeError):
                details = {}
        return {
            "transport": "named-pipe",
            "running": self.running,
            "pipe": str(details.get("pipe") or self.pipe_name),
            "peer_validation": NAMED_PIPE_PEER_SOURCE,
            "requests": self._requests,
            **details,
        }

    def _peer_pid(self, connection: Any) -> int | None:
        if self.client_pid_of is not None:
            return self.client_pid_of(connection)
        client_pid = getattr(connection, "client_pid", None)
        if callable(client_pid):
            pid = client_pid()
            if pid:
                return int(pid)
        handle = getattr(connection, "handle", None)
        if handle:
            return read_named_pipe_client_pid(int(handle))
        return None

    def _serve(self) -> None:
        while not self._stop.is_set():
            transport = self._transport
            if transport is None:
                return
            try:
                connection = transport.accept(timeout=0.5)
            except Exception:  # noqa: BLE001 - one bad accept must not kill the server
                continue
            if connection is None:
                continue
            try:
                self._handle_connection(connection)
            finally:
                try:
                    connection.close()
                except (OSError, ValueError):
                    pass

    def _handle_connection(self, connection: Any) -> None:
        response: dict[str, Any]
        try:
            request = decode_broker_message_from(connection.recv, max_bytes=MAX_MESSAGE_BYTES)
            pid = self._peer_pid(connection)
            credentials = (
                SocketPeerCredentials(
                    pid=int(pid), uid=None, gid=None, source=NAMED_PIPE_PEER_SOURCE,
                )
                if pid
                else None
            )
            peer = collect_broker_peer(
                credentials,
                launcher_pid=self.launcher_pid,
                launcher_identity=self.launcher_identity,
                launcher_verified=self.launcher_verified,
                helper_id=self.helper_id,
                parent_of=self.parent_of,
            )
            token = str(request.get("token") or "")
            if not token:
                raise PeerTransportError(CUA_BROKER_UNAUTHORIZED, "Broker request has no token.")
            session_id = request.get("session_id")
            scope = request.get("scope")
            generation = request.get("generation")
            verified = self.broker.verify(
                token,
                helper_id=self.helper_id,
                peer=peer,
                session_id=str(session_id) if session_id is not None else None,
                scope=str(scope) if scope is not None else None,
                generation=int(generation) if generation is not None else None,
            )
            payload = request.get("payload")
            response = dict(self.handler(
                {"request": request, "token": verified.as_dict(), "payload": payload},
                peer,
            ))
            response.setdefault("ok", True)
            self._requests += 1
        except BrokerAuthError as exc:
            response = {"ok": False, "code": exc.code, "error": exc.message}
        except PeerTransportError as exc:
            response = {"ok": False, "code": exc.code, "error": exc.message}
        except (ValueError, TypeError, KeyError) as exc:
            response = {"ok": False, "code": CUA_BROKER_UNAUTHORIZED,
                        "error": f"Broker request is invalid: {exc}"}
        try:
            connection.sendall(encode_broker_message(response))
        except (OSError, PeerTransportError):
            pass


def peer_transport_capabilities() -> dict[str, Any]:
    """Advertise what this build can actually verify (never pretends)."""
    named_pipe = named_pipe_supported()
    if named_pipe:
        transport = "named-pipe"
        detail = (
            "Named-pipe peer validation is available (GetNamedPipeClientProcessId); "
            "the helper lifecycle must still verify the executable signature before "
            "launcher_verified is set."
        )
    elif peer_validation_supported():
        transport = "af-unix"
        detail = (
            "Socket peer credentials are available; the signed helper installer "
            "must still supply launcher_verified before routes are permitted."
        )
    else:
        transport = "unavailable"
        detail = (
            "This platform has no usable kernel peer credentials; the broker fails "
            "closed instead of accepting an unauthenticated loopback connection."
        )
    return {
        "transport": transport,
        "peer_validation": peer_validation_supported(),
        "named_pipe_client_pid": named_pipe,
        "named_pipe_server": named_pipe,
        "launcher_signature_verification": False,
        "authenticode_seam": sys.platform.startswith("win"),
        "detail": detail,
    }


__all__ = [
    "SocketPeerCredentials",
    "PeerTransportError",
    "NAMED_PIPE_PEER_SOURCE",
    "read_socket_peer_credentials",
    "read_named_pipe_client_pid",
    "peer_validation_supported",
    "named_pipe_supported",
    "is_process_descendant",
    "collect_broker_peer",
    "encode_broker_message",
    "decode_broker_message",
    "decode_broker_message_from",
    "send_broker_message",
    "default_broker_socket_path",
    "default_broker_pipe_name",
    "WindowsNamedPipeConnection",
    "WindowsNamedPipeTransport",
    "BrokerSocketServer",
    "BrokerSocketClient",
    "BrokerPipeServer",
    "peer_transport_capabilities",
]
