"""HPACK-49 auth primitives: real hashing, tokens, state files and the limiter."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from atlas.api.dashboard_auth import (
    AuthSetupError,
    WeakPasswordError,
    create_auth_service,
    hash_password,
    password_strength_error,
    verify_password,
)
from atlas.api.dashboard_auth.limiter import LoginRateLimiter
from atlas.api.dashboard_auth.state import AuthState, AuthStateError
from atlas.api.dashboard_auth.tokens import issue_token, verify_token

pytestmark = pytest.mark.unit

PASSWORD = "correct-horse-battery"
FAST = {"password_iterations": 1_000}


def _service(tmp_path: Path):
    return create_auth_service(tmp_path / "root", **FAST)


def test_password_hash_and_verify() -> None:
    with pytest.raises(WeakPasswordError):
        hash_password("short")
    with pytest.raises(WeakPasswordError):
        hash_password("aaaaaaaa")

    encoded = hash_password(PASSWORD, iterations=1_000)
    assert encoded.startswith("pbkdf2_sha256$1000$")
    parts = encoded.split("$")
    assert len(parts) == 4 and parts[1] == "1000"
    assert verify_password(PASSWORD, encoded) is True
    assert verify_password(PASSWORD + "x", encoded) is False
    assert verify_password(PASSWORD, None) is False
    assert verify_password(PASSWORD, "garbage") is False
    assert verify_password(PASSWORD, "scrypt$1$2$3$abcd$ef") is False

    salted_again = hash_password(PASSWORD, iterations=1_000)
    assert salted_again != encoded
    assert verify_password(PASSWORD, salted_again) is True
    assert password_strength_error(PASSWORD) is None
    assert password_strength_error("short") is not None
    assert password_strength_error("        ") is not None


def test_token_expiry_rotation_and_tampering() -> None:
    secret = b"a" * 32
    issued = issue_token(secret, now=1_000.0, ttl_seconds=60)
    assert verify_token(issued.token, [secret], now=1_000.0) is not None
    assert verify_token(issued.token, [secret], now=1_059.0) is not None
    assert verify_token(issued.token, [secret], now=1_060.0) is None
    assert verify_token(issued.token, [b"b" * 32], now=1_000.0) is None
    assert verify_token(None, [secret], now=1_000.0) is None
    assert verify_token("v1.abc.def", [secret], now=1_000.0) is None
    assert verify_token(issued.token, [], now=1_000.0) is None

    header, payload, signature = issued.token.split(".")
    tampered = ".".join((header, payload[:-2] + "AA", signature))
    assert verify_token(tampered, [secret], now=1_000.0) is None

    rotated = b"c" * 32
    assert verify_token(issued.token, [rotated, secret], now=1_000.0) is not None


def test_token_rejects_future_issue_and_bad_shape() -> None:
    secret = b"d" * 32
    ahead = issue_token(secret, now=10_000.0, ttl_seconds=60)
    assert verify_token(ahead.token, [secret], now=1_000.0) is None
    claims = verify_token(ahead.token, [secret], now=10_000.0)
    assert claims is not None
    assert claims.subject == "dashboard"
    assert claims.jti


def test_service_setup_login_and_file_contents(tmp_path: Path) -> None:
    service = _service(tmp_path)
    assert service.configured is False

    with pytest.raises(AuthSetupError) as weak:
        service.setup_password("short")
    assert weak.value.code == "weak_password"

    service.setup_password(PASSWORD)
    assert service.configured is True
    with pytest.raises(AuthSetupError) as again:
        service.setup_password("another-long-password")
    assert again.value.code == "already_configured"

    assert service.authenticate("wrong-password") is None
    grant = service.authenticate(PASSWORD)
    assert grant is not None
    claims = service.verify_session(grant.token)
    assert claims is not None and claims.jti == grant.claims.jti
    assert service.verify_session(grant.token, now=grant.claims.expires_at) is None
    assert service.verify_session("v1.bad.token") is None

    password_file = service.state.password_path
    secret_file = service.state.secret_path
    raw_password = password_file.read_text(encoding="utf-8")
    record = json.loads(raw_password)
    assert record["password_hash"].startswith("pbkdf2_sha256$")
    assert PASSWORD not in raw_password
    secret_raw = secret_file.read_text(encoding="utf-8").strip()
    assert secret_raw and PASSWORD not in secret_raw
    assert len(base64.urlsafe_b64decode(secret_raw + "=" * (-len(secret_raw) % 4))) == 32
    if os.name == "posix":
        assert password_file.stat().st_mode & 0o777 == 0o600
        assert secret_file.stat().st_mode & 0o777 == 0o600

    audit_path = service.audit.path
    audit_text = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
    assert PASSWORD not in audit_text


def test_service_rotation_keeps_old_token_valid(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.setup_password(PASSWORD)
    grant = service.authenticate(PASSWORD)
    assert grant is not None
    assert len(service.state.read_signature_secrets()) == 1

    service.rotate_secret()
    secrets = service.state.read_signature_secrets()
    assert len(secrets) == 2
    assert service.verify_session(grant.token) is not None

    new_grant = service.authenticate(PASSWORD)
    assert new_grant is not None
    assert new_grant.claims.jti != grant.claims.jti


def test_state_rejects_malformed_secret_file(tmp_path: Path) -> None:
    state = AuthState(tmp_path / "root")
    state.auth_dir.mkdir(parents=True, exist_ok=True)
    state.secret_path.write_text("", encoding="utf-8")
    with pytest.raises(AuthStateError):
        state.set_signature_secret()
    with pytest.raises(AuthStateError):
        state.read_signature_secrets()


def test_limiter_window_reset_and_bounded_memory() -> None:
    clock = {"now": 100.0}
    limiter = LoginRateLimiter(
        max_attempts=5, window_seconds=300.0, clock=lambda: clock["now"],
    )
    for _ in range(5):
        limiter.record_failure("10.0.0.5")
    assert limiter.retry_after("10.0.0.5") > 0
    assert limiter.retry_after("10.0.0.6") == 0.0

    clock["now"] += 301.0
    assert limiter.retry_after("10.0.0.5") == 0.0

    limiter.record_failure("10.0.0.5")
    limiter.reset("10.0.0.5")
    assert limiter.retry_after("10.0.0.5") == 0.0
    assert limiter.tracked_keys() == 0

    bounded = LoginRateLimiter(max_attempts=2, window_seconds=60.0, max_tracked=2)
    for key in ("a", "b", "c"):
        bounded.record_failure(key)
    assert bounded.tracked_keys() == 2


def test_limiter_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError):
        LoginRateLimiter(max_attempts=0)
    with pytest.raises(ValueError):
        LoginRateLimiter(window_seconds=0)
    with pytest.raises(ValueError):
        LoginRateLimiter(max_tracked=0)
