from __future__ import annotations

import base64
import json

import pytest

from atlas.session_projection.cursors import (
    SessionCursorError,
    decode_compound_cursor,
    decode_cursor,
    encode_compound_cursor,
    encode_cursor,
    next_cursor,
    request_fingerprint,
)


REQUEST = {"query": "你好", "filters": {"role": ["assistant", "user"]}, "limit": 25}


def _decode(
    token: str, *, request=REQUEST, generation="corpus-7", scope="messages", instance="run-a",
):
    return decode_cursor(
        token, instance=instance, scope=scope, request=request, generation=generation,
    )


def test_cursor_round_trip_binds_request_scope_instance_and_generation():
    token = encode_cursor(
        instance="run-a", scope="messages", request=REQUEST, generation="corpus-7", offset=50,
    )

    assert _decode(token) == 50
    assert request_fingerprint(REQUEST) == request_fingerprint(
        {"limit": 25, "filters": {"role": ["assistant", "user"]}, "query": "你好"},
    )
    with pytest.raises(SessionCursorError, match="normalized query"):
        _decode(token, request={**REQUEST, "query": "different"})
    with pytest.raises(SessionCursorError, match="normalized query"):
        _decode(token, scope="events")
    with pytest.raises(SessionCursorError, match="normalized query"):
        _decode(token, instance="new-process")
    with pytest.raises(SessionCursorError) as stale:
        _decode(token, generation="corpus-8")
    assert stale.value.code == "SESSION_QUERY_STALE_CURSOR"


def test_cursor_rejects_malformed_and_invalid_offsets():
    with pytest.raises(SessionCursorError):
        _decode("not a cursor")
    for offset in (-1, True, 1.5):
        with pytest.raises(ValueError, match="non-negative integer"):
            encode_cursor(
                instance="run-a", scope="messages", request=REQUEST,
                generation="corpus-7", offset=offset,
            )


def test_cursor_rejects_unknown_versions_and_only_continues_after_lookahead():
    token = encode_cursor(
        instance="run-a", scope="messages", request=REQUEST, generation="corpus-7", offset=10,
    )
    payload = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    payload["version"] = 99
    invalid = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    with pytest.raises(SessionCursorError):
        _decode(invalid)

    assert next_cursor(
        instance="run-a", scope="messages", request=REQUEST,
        generation="corpus-7", offset=25, has_more=False,
    ) is None
    assert _decode(next_cursor(
        instance="run-a", scope="messages", request=REQUEST,
        generation="corpus-7", offset=25, has_more=True,
    ) or "") == 25


@pytest.mark.unit
def test_compound_cursor_round_trip_binds_session_term_scope_limit_and_generation():
    offsets = {"section_offset": 3, "text_offset": 120}
    token = encode_compound_cursor(
        instance="run-a", scope="context_read", term="source-42", session="session-9",
        limit=10, generation="corpus-7", offsets=offsets,
    )
    kwargs = dict(
        instance="run-a", scope="context_read", term="source-42", session="session-9",
        limit=10, generation="corpus-7",
    )
    assert decode_compound_cursor(token, **kwargs) == offsets

    for changed in (
        {**kwargs, "term": "different"},
        {**kwargs, "session": "other-session"},
        {**kwargs, "scope": "context_search"},
        {**kwargs, "limit": 11},
        {**kwargs, "instance": "new-process"},
    ):
        with pytest.raises(SessionCursorError, match="normalized query"):
            decode_compound_cursor(token, **changed)
    with pytest.raises(SessionCursorError) as stale:
        decode_compound_cursor(token, **{**kwargs, "generation": "corpus-8"})
    assert stale.value.code == "SESSION_QUERY_STALE_CURSOR"


@pytest.mark.unit
def test_compound_cursor_rejects_invalid_positions_and_preserves_scalar_api():
    base = dict(
        instance="run-a", scope="context_read", term="", session="session-9",
        limit=10, generation="corpus-7",
    )
    for offsets in ({}, {"section": -1}, {"section": True}, {"": 1}, {1: 2}):
        with pytest.raises(ValueError):
            encode_compound_cursor(**base, offsets=offsets)

    scalar = encode_cursor(
        instance="run-a", scope="messages", request=REQUEST, generation="corpus-7", offset=7,
    )
    assert decode_cursor(
        scalar, instance="run-a", scope="messages", request=REQUEST, generation="corpus-7",
    ) == 7
