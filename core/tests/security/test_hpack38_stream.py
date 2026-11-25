"""HPACK-38 / E-24: settled-boundary streamed egress redaction.

For each required secret shape the same text is fed in two and three chunks with
the cut at every character position. The assertions are the contract:

* every frame is a prefix extension of the previous one (the boundary never retreats);
* no frame and no flush tail contains the complete secret or an 8+ char run of it;
* the concatenation of the final settled frame and ``flush()`` is fully redacted;
* ``flush()`` is idempotent and ``feed()`` after it raises.
"""

from __future__ import annotations

import pytest

from atlas.security.redaction import (
    StreamEgressRedactor,
    clear_vault_redaction_values,
    redact_for_egress,
    register_vault_redaction_value,
)

pytestmark = pytest.mark.unit

# text, the secret that must never surface, and whether the streamed full text must be
# byte-identical to the one-shot egress scrub (the auth-header pass and the bearer residue
# fold produce a shorter ``***`` mask in streaming, both fully redacted).
CASES = [
    (
        "bearer",
        "prefix Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789 suffix",
        "abcdefghijklmnopqrstuvwxyz0123456789",
        False,
    ),
    (
        "password",
        'config password="hunter2secret" done',
        "hunter2secret",
        True,
    ),
    (
        "db_url",
        "DSN: postgresql://app:s3cret-stream@db.example.com:5432/appdb trailing",
        "s3cret-stream",
        True,
    ),
    (
        "pem",
        "here -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234567890abcdef\n"
        "-----END RSA PRIVATE KEY----- done",
        "MIIEowIBAAKCAQEA1234567890abcdef",
        True,
    ),
    (
        "sk",
        "token sk-abcdefghijklmnop1234567890 end",
        "abcdefghijklmnop1234567890",
        True,
    ),
    (
        "akia",
        "id AKIAABCDEFGHIJKLMNOP end",
        "ABCDEFGHIJKLMNOP",
        True,
    ),
    (
        "ghp",
        "pat ghp_abcdefghij1234567890 end",
        "abcdefghij1234567890",
        True,
    ),
]


def _assert_no_partial(output: str, secret: str) -> None:
    assert secret not in output
    for size in range(8, len(secret) + 1):
        assert secret[:size] not in output, f"prefix of {size} chars surfaced: {secret[:size]!r}"
        assert secret[-size:] not in output, f"suffix of {size} chars surfaced: {secret[-size:]!r}"


def _run_chunks(text: str, cuts: list[int]) -> tuple[list[str], str]:
    redactor = StreamEgressRedactor()
    frames: list[str] = []
    previous = 0
    for cut in [*cuts, len(text)]:
        frames.append(redactor.feed(text[previous:cut]))
        previous = cut
    tail = redactor.flush()
    return frames, tail


@pytest.mark.parametrize("name,text,secret,must_equal_egress", CASES, ids=[case[0] for case in CASES])
def test_stream_two_way_cut_at_every_position(name, text, secret, must_equal_egress):
    for cut in range(len(text) + 1):
        frames, tail = _run_chunks(text, [cut])
        assert len(frames) == 2
        assert frames[1].startswith(frames[0]), f"{name}: boundary moved back at cut {cut}"
        joined = frames[-1] + tail
        _assert_no_partial(frames[-1], secret)
        _assert_no_partial(joined, secret)
        assert "suffix" in joined or "done" in joined or "end" in joined or "trailing" in joined
        if must_equal_egress:
            assert joined == redact_for_egress(text), f"{name}: full text differs at cut {cut}"
        else:
            assert redact_for_egress(joined) == joined, f"{name}: joined text is not a fixpoint"


@pytest.mark.parametrize("name,text,secret,must_equal_egress", CASES, ids=[case[0] for case in CASES])
def test_stream_three_way_cuts_at_every_position(name, text, secret, must_equal_egress):
    third = max(1, len(text) // 3)
    for cut1 in range(len(text) + 1):
        cut2 = min(len(text), cut1 + third)
        frames, tail = _run_chunks(text, [cut1, cut2])
        for previous, current in zip(frames, frames[1:]):
            assert current.startswith(previous), f"{name}: retreat at {cut1}/{cut2}"
        joined = frames[-1] + tail
        _assert_no_partial(frames[-1], secret)
        _assert_no_partial(joined, secret)
        if must_equal_egress:
            assert joined == redact_for_egress(text), f"{name}: full text differs at {cut1}/{cut2}"


def test_stream_feed_returns_complete_settled_prefix_and_flush_is_idempotent():
    text = "hello world\nthis is ordinary text.\n"
    redactor = StreamEgressRedactor()
    frames = [redactor.feed(ch) for ch in text]
    for previous, current in zip(frames, frames[1:]):
        assert current.startswith(previous)
    assert frames[-1] == text  # ordinary text settles completely
    assert redactor.flush() == ""
    assert redactor.flush() == ""
    with pytest.raises(RuntimeError):
        redactor.feed("more")


def test_stream_feed_delta_reconstructs_the_settled_prefix():
    text = "alpha beta gamma delta epsilon zeta eta theta"
    redactor = StreamEgressRedactor()
    deltas = [redactor.feed_delta(text[i:i + 3]) for i in range(0, len(text), 3)]
    assert "".join(deltas) == text
    assert redactor.flush() == ""


def test_stream_holds_a_registered_vault_value_until_flush():
    secret = "Vault-Pass-9f3a2b"
    register_vault_redaction_value(secret)
    try:
        text = f"the page displayed {secret} and more"
        redactor = StreamEgressRedactor()
        emitted = ""
        for ch in text:
            emitted = redactor.feed(ch)
            assert secret not in emitted
        tail = redactor.flush()
        joined = emitted + tail
        assert secret not in joined
        assert "the page displayed" in joined and "and more" in joined
    finally:
        clear_vault_redaction_values()


def test_stream_never_reveals_a_private_key_body_at_any_cut():
    text = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
        "QyNTUxOQAAACDq9f3a2b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6\n"
        "-----END OPENSSH PRIVATE KEY-----\n"
    )
    bodies = [
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW",
        "QyNTUxOQAAACDq9f3a2b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6",
    ]
    for cut in range(0, len(text) + 1, 7):
        frames, tail = _run_chunks(text, [cut])
        joined = frames[-1] + tail
        for body in bodies:
            assert body not in joined
            assert body[:16] not in joined


def test_stream_flush_fails_closed_when_redaction_raises(monkeypatch):
    import atlas.security.redaction.stream as stream_module

    redactor = StreamEgressRedactor()
    redactor.feed("hello world")
    monkeypatch.setattr(stream_module, "redact_to_fixpoint", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert redactor.flush() == "[redaction-unavailable]"


@pytest.mark.parametrize(
    "label",
    [
        "Authorization: Bearer ",
        "proxy-authorization: Basic ",
        "password=",
        "api_key=",
        "Private-Lines:",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----\n",
    ],
)
def test_stream_holds_an_open_label_until_it_completes(label):
    redactor = StreamEgressRedactor()
    for ch in label:
        assert redactor.feed(ch).strip() == "", f"open label leaked early: {label!r}"
    redactor.flush()


OPEN_LABEL_CASES = [
    ("api_key", 'api_key="opaque-value-9f3a2b"', "opaque-value-9f3a2b"),
    ("bearer_unclosed", "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghijklmnopqrstuvwxyz0123456789"),
    (
        "private_lines",
        "Private-Lines: 2\nAAAABBBBCCCCDDDDEEEE\nFFFFGGGGHHHHIIIIJJJJ\n",
        "FFFFGGGGHHHHIIIIJJJJ",
    ),
    (
        "pem_partial",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234567890abcdef\n",
        "MIIEowIBAAKCAQEA1234567890abcdef",
    ),
]


@pytest.mark.parametrize("name,text,secret", OPEN_LABEL_CASES, ids=[c[0] for c in OPEN_LABEL_CASES])
def test_stream_open_label_value_masked_at_every_cut(name, text, secret):
    for cut in range(len(text) + 1):
        frames, tail = _run_chunks(text, [cut])
        assert frames[1].startswith(frames[0])
        joined = frames[-1] + tail
        _assert_no_partial(joined, secret)


STREAM_SCHEME_BODY = "abcdefghijklmnopqrstuvwxyz0123456789"
SCHEME_ASSIGNMENT_CASES = [
    ("credential_colon", f"credential: Bearer {STREAM_SCHEME_BODY} done", STREAM_SCHEME_BODY),
    ("credential_equals", f"credential=Bearer {STREAM_SCHEME_BODY} done", STREAM_SCHEME_BODY),
    ("api_key_spaced", f"api_key = Bearer {STREAM_SCHEME_BODY} done", STREAM_SCHEME_BODY),
    ("json", f'"credential": "Bearer {STREAM_SCHEME_BODY}" done', STREAM_SCHEME_BODY),
    ("basic", "password: Basic dXNlcjpwYXNzd29yZA== done", "dXNlcjpwYXNzd29yZA=="),
]


@pytest.mark.parametrize("name,text,secret", SCHEME_ASSIGNMENT_CASES, ids=[c[0] for c in SCHEME_ASSIGNMENT_CASES])
def test_stream_scheme_assignment_masked_at_every_cut(name, text, secret):
    # Includes the historical failure shape: the boundary between "credential: Bear" and
    # "er <token>" (and every other position) must not emit the scheme body early.
    for cut in range(len(text) + 1):
        frames, tail = _run_chunks(text, [cut])
        assert frames[1].startswith(frames[0])
        _assert_no_partial(frames[-1], secret)
        _assert_no_partial(frames[-1] + tail, secret)
        # A three-way cut at the same position and one character later.
        frames3, tail3 = _run_chunks(text, [cut, min(len(text), cut + 1)])
        for previous, current in zip(frames3, frames3[1:]):
            assert current.startswith(previous)
        _assert_no_partial(frames3[-1] + tail3, secret)


def test_stream_exact_b2_failing_chunk_pair_is_safe():
    """The exact split that failed B2 integration: ``credential: Bear`` + ``er <token>``."""
    body = STREAM_SCHEME_BODY
    redactor = StreamEgressRedactor()
    first = redactor.feed("credential: Bear")
    second = redactor.feed(f"er {body}")
    tail = redactor.flush()
    for emitted in (first, second, second + tail):
        assert body not in emitted
        assert body[:16] not in emitted
        assert body[-16:] not in emitted
    assert second.startswith(first)
    assert "credential" in (second + tail)