"""CUA helper peer/socket validation scaffolding tests.

No signed helper exists; these tests verify the transport refuses to fabricate
identity and that kernel credentials, process ancestry and one-time broker
tokens compose into a fail-closed gate.
"""

from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

import pytest

from atlas.cua.broker import HelperBroker
from atlas.cua.peer_transport import (
    BrokerSocketClient,
    BrokerSocketServer,
    PeerTransportError,
    SocketPeerCredentials,
    collect_broker_peer,
    decode_broker_message,
    encode_broker_message,
    is_process_descendant,
    peer_validation_supported,
    read_socket_peer_credentials,
)

pytestmark = pytest.mark.unit


def test_process_descendant_walks_parent_chain_with_cycle_guard() -> None:
    parents = {500: 400, 400: 300, 300: 42}
    assert is_process_descendant(500, 42, parent_of=parents) is True
    assert is_process_descendant(400, 42, parent_of=parents) is True
    assert is_process_descendant(300, 42, parent_of=parents) is True
    assert is_process_descendant(42, 42, parent_of=parents) is True
    assert is_process_descendant(500, 999, parent_of=parents) is False
    assert is_process_descendant(500, 42, parent_of={500: 400, 400: 500}) is False


def test_collect_peer_requires_kernel_credentials_and_signature() -> None:
    credentials = SocketPeerCredentials(pid=500, uid=1000, gid=1000, source="SO_PEERCRED")
    with pytest.raises(PeerTransportError):
        collect_broker_peer(None, launcher_pid=400, launcher_identity="launcher",
                            launcher_verified=True)
    with pytest.raises(PeerTransportError):
        collect_broker_peer(SocketPeerCredentials(pid=0, uid=1000, gid=1000, source="none"),
                            launcher_pid=400, launcher_identity="launcher", launcher_verified=True)
    with pytest.raises(PeerTransportError):
        collect_broker_peer(credentials, launcher_pid=400, launcher_identity="launcher",
                            launcher_verified=False)
    with pytest.raises(PeerTransportError):
        collect_broker_peer(credentials, launcher_pid=400, launcher_identity="launcher",
                            launcher_verified=True, parent_of={500: 999})
    peer = collect_broker_peer(
        credentials, launcher_pid=400, launcher_identity="launcher",
        launcher_verified=True, helper_id="helper", parent_of={500: 400},
    )
    assert peer.pid == 500
    assert peer.launcher_pid == 400
    assert peer.in_launcher_tree is True
    assert peer.launcher_verified is True
    assert peer.helper_id == "helper"


def test_broker_token_verifies_with_transport_peer() -> None:
    broker = HelperBroker(b"x" * 32)
    credentials = SocketPeerCredentials(pid=500, uid=1000, gid=1000, source="SO_PEERCRED")
    peer = collect_broker_peer(
        credentials, launcher_pid=400, launcher_identity="launcher",
        launcher_verified=True, parent_of={500: 400},
    )
    token = broker.mint(helper_id="helper", launcher_pid=400, launcher_identity="launcher")
    verified = broker.verify(token.token, helper_id="helper", peer=peer)
    assert verified.helper_id == "helper"
    with pytest.raises(Exception):
        broker.verify(token.token, helper_id="helper", peer=peer)


def test_message_framing_roundtrip_and_size_limit() -> None:
    left, right = socket.socketpair()
    try:
        left.settimeout(2)
        right.settimeout(2)
        left.sendall(encode_broker_message({"token": "abc", "n": 1}))
        assert decode_broker_message(right) == {"token": "abc", "n": 1}
    finally:
        left.close()
        right.close()
    with pytest.raises(PeerTransportError):
        encode_broker_message({"blob": "x" * 1000}, max_bytes=10)


def test_socket_peer_credentials_are_kernel_backed_or_absent() -> None:
    left, right = socket.socketpair()
    try:
        credentials = read_socket_peer_credentials(right)
    finally:
        left.close()
        right.close()
    if peer_validation_supported():
        assert credentials is not None
        assert credentials.pid > 0
        assert credentials.verified is True
    else:
        assert credentials is None


@pytest.mark.skipif(not peer_validation_supported(), reason="AF_UNIX peer credentials unavailable on this OS")
def test_broker_socket_server_roundtrip(tmp_path: Path) -> None:
    socket_path = Path("/tmp") / f"atlas-cua-test-{threading.get_ident()}.sock"
    broker = HelperBroker(b"y" * 32)
    import os

    token = broker.mint(
        helper_id="helper", launcher_pid=os.getpid(),
        launcher_identity="python-test",
    )
    server = BrokerSocketServer(
        broker, helper_id="helper", launcher_pid=os.getpid(),
        launcher_identity="python-test", launcher_verified=True,
        socket_path=socket_path,
        handler=lambda request, peer: {"ok": True, "pid": peer.pid},
    )
    server.start()
    try:
        client = BrokerSocketClient(socket_path)
        response = client.request({"token": token.token, "payload": {"action": "status"}})
        assert response["ok"] is True
        assert response["pid"] == os.getpid()
        replay = client.request({"token": token.token})
        assert replay["ok"] is False
        assert replay["code"] == "CUA_BROKER_REPLAY"
        missing = client.request({"payload": {}})
        assert missing["ok"] is False
    finally:
        server.stop()


def test_server_refuses_unverified_launcher(tmp_path: Path) -> None:
    if not peer_validation_supported():
        with pytest.raises(PeerTransportError):
            BrokerSocketServer(
                HelperBroker(b"z" * 32), helper_id="helper", launcher_pid=1,
                launcher_identity="launcher", launcher_verified=False,
                socket_path=tmp_path / "broker.sock",
            )
        return
    import os

    socket_path = Path("/tmp") / f"atlas-cua-unverified-{threading.get_ident()}.sock"
    broker = HelperBroker(b"z" * 32)
    token = broker.mint(helper_id="helper", launcher_pid=os.getpid(),
                        launcher_identity="launcher")
    server = BrokerSocketServer(
        broker, helper_id="helper", launcher_pid=os.getpid(),
        launcher_identity="launcher", launcher_verified=False,
        socket_path=socket_path,
    )
    server.start()
    try:
        response = BrokerSocketClient(socket_path).request({"token": token.token})
        assert response["ok"] is False
        assert response["code"] == "CUA_BROKER_UNAUTHORIZED"
    finally:
        server.stop()
