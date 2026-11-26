"""Wire-protocol tests for the out-of-process plugin host (real codec, no subprocess)."""

from __future__ import annotations

import json

import pytest

from atlas.plugins.isolation_host import protocol


@pytest.mark.unit
def test_encode_decode_roundtrip_keeps_unicode_and_one_line():
    message = protocol.make_request(
        7, "invoke", {"capability": "echo", "payload": {"value": "中文值"}},
    )
    frame = protocol.encode_message(message)
    assert isinstance(frame, bytes)
    assert frame.endswith(b"\n")
    assert frame.count(b"\n") == 1
    assert b"\\u4e2d" not in frame  # ensure_ascii=False
    assert protocol.decode_message(frame) == message


@pytest.mark.unit
def test_encode_rejects_non_object_and_unserializable_payloads():
    with pytest.raises(TypeError):
        protocol.encode_message(["not", "a", "dict"])
    with pytest.raises(protocol.MalformedMessage):
        protocol.encode_message({"jsonrpc": "2.0", "id": 1, "result": object()})
    with pytest.raises(protocol.MalformedMessage):
        protocol.encode_message({"jsonrpc": "2.0", "id": 1, "result": float("nan")})


@pytest.mark.unit
def test_message_size_limits_on_encode_and_decode():
    oversized_text = "é" * (protocol.MAX_MESSAGE_BYTES // 2 + 16)
    with pytest.raises(protocol.MessageTooLarge):
        protocol.encode_message({"jsonrpc": "2.0", "id": 1, "result": oversized_text})
    with pytest.raises(protocol.MessageTooLarge):
        protocol.decode_message(b"x" * (protocol.MAX_MESSAGE_BYTES + 1))


@pytest.mark.unit
def test_decode_blank_lines_and_malformed_frames():
    assert protocol.decode_message(b"") is None
    assert protocol.decode_message(b" \r\n\t") is None
    for raw in (
        b"not json",
        b"[1, 2, 3]",
        b'{"id": 1, "result": 2}',
        b'{"jsonrpc": "1.0", "id": 1, "result": 2}',
        b'{"jsonrpc": "2.0", "id": 1, "result": NaN}',
        b"\xff\xfe",
    ):
        with pytest.raises(protocol.MalformedMessage):
            protocol.decode_message(raw)


@pytest.mark.unit
def test_factory_shapes_match_jsonrpc():
    assert protocol.make_request(1, "ping") == {
        "jsonrpc": "2.0", "id": 1, "method": "ping",
    }
    assert protocol.make_request(2, "invoke", {"capability": "echo"}) == {
        "jsonrpc": "2.0", "id": 2, "method": "invoke", "params": {"capability": "echo"},
    }
    assert protocol.make_result(3, {"ok": True}) == {
        "jsonrpc": "2.0", "id": 3, "result": {"ok": True},
    }
    assert protocol.make_error(4, -32003, "denied") == {
        "jsonrpc": "2.0", "id": 4, "error": {"code": -32003, "message": "denied"},
    }
    assert protocol.make_error(None, protocol.PARSE_ERROR, "bad")["error"] == {
        "code": -32700, "message": "bad",
    }
    assert protocol.make_error(5, -32601, "missing", {"method": "x"})["error"]["data"] == {
        "method": "x",
    }
    assert protocol.make_notification("shutdown") == {
        "jsonrpc": "2.0", "method": "shutdown",
    }
    assert protocol.make_notification("note", {"a": 1})["params"] == {"a": 1}


@pytest.mark.unit
def test_error_code_constants_are_stable():
    assert protocol.PARSE_ERROR == -32700
    assert protocol.INVALID_REQUEST == -32600
    assert protocol.METHOD_NOT_FOUND == -32601
    assert protocol.INVALID_PARAMS == -32602
    assert protocol.INTERNAL_ERROR == -32603
    assert protocol.HOST_UNAUTHORIZED == -32001
    assert protocol.HOST_TIMEOUT == -32002
    assert protocol.CAPABILITY_DENIED == -32003
    assert protocol.CAPABILITY_FAILED == -32004
    assert protocol.PROTOCOL_VERSION == 1
    assert protocol.MAX_MESSAGE_BYTES == 1_048_576


@pytest.mark.unit
def test_handshake_request_roundtrip_and_strict_validation(tmp_path):
    request = protocol.HandshakeRequest(
        token="channel-token-value",
        package_dir=str(tmp_path),
        capabilities=("echo", "slow"),
        protocol=protocol.PROTOCOL_VERSION,
        plugin_name="probe",
    )
    encoded = request.to_dict()
    assert json.loads(json.dumps(encoded)) == encoded
    assert protocol.HandshakeRequest.from_dict(encoded) == request
    assert protocol.HandshakeRequest.from_dict(encoded, known={"echo", "slow"}) == request

    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict(encoded, known={"echo"})
    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict({**encoded, "extra": True})
    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict({**encoded, "package_dir": "relative/dir"})
    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict({**encoded, "capabilities": ["Echo!"]})
    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict({**encoded, "capabilities": ["echo", "echo"]})
    with pytest.raises(ValueError):
        protocol.HandshakeRequest.from_dict({**encoded, "token": ""})


@pytest.mark.unit
def test_handshake_result_roundtrip_and_strict_validation():
    result = protocol.HandshakeResult(
        ok=True,
        protocol=protocol.PROTOCOL_VERSION,
        plugin="probe",
        capabilities=("echo",),
        error=None,
    )
    encoded = result.to_dict()
    assert protocol.HandshakeResult.from_dict(encoded) == result

    with pytest.raises(ValueError):
        protocol.HandshakeResult.from_dict({**encoded, "unexpected": 1})
    with pytest.raises(ValueError):
        protocol.HandshakeResult.from_dict({"ok": True, "protocol": 1, "plugin": "probe"})
    with pytest.raises(ValueError):
        protocol.HandshakeResult.from_dict({**encoded, "ok": "yes"})
    with pytest.raises(ValueError):
        protocol.HandshakeResult.from_dict({**encoded, "capabilities": ["Bad Name"]})
