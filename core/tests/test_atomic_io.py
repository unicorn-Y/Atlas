"""Unit tests for :mod:`atlas.atomic_io` and its two migrated callers.

The retry policy is asserted by injecting a fake ``sleep`` so the real
10/20/40/80/160 ms wait never happens in the suite.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from atlas import atomic_io
from atlas.models import credential_store
from atlas.plugins.build_approval import BuildApprovalPolicy

pytestmark = pytest.mark.unit


def _permission_error(*, winerror: int | None = None, errno_value: int = errno.EACCES) -> PermissionError:
    exc = PermissionError(errno_value, "transient Windows sharing failure")
    if winerror is not None:
        exc.winerror = winerror
    return exc


def test_retry_sequence_is_five_exponential_backoffs() -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def operation() -> None:
        attempts.append(len(attempts) + 1)
        if len(attempts) < 6:
            raise _permission_error(winerror=5)

    atomic_io.retry_replace(operation, sleep=sleeps.append)

    assert len(attempts) == 6  # one initial attempt + five retries
    assert sleeps == [0.010, 0.020, 0.040, 0.080, 0.160]


def test_permission_error_is_retried_five_times_then_reraised() -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def operation() -> None:
        attempts.append(len(attempts) + 1)
        raise _permission_error(winerror=32)

    with pytest.raises(PermissionError) as raised:
        atomic_io.retry_replace(operation, sleep=sleeps.append)

    assert raised.value.winerror == 32
    assert len(attempts) == 6
    assert sleeps == [0.010, 0.020, 0.040, 0.080, 0.160]


def test_non_transient_permission_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(atomic_io, "_WINDOWS", False)
    sleeps: list[float] = []
    attempts: list[int] = []

    def operation() -> None:
        attempts.append(1)
        raise _permission_error(errno_value=errno.ENOENT)

    with pytest.raises(PermissionError):
        atomic_io.retry_replace(operation, sleep=sleeps.append)

    assert len(attempts) == 1
    assert sleeps == []


def test_bare_eacces_is_transient_only_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _permission_error(errno_value=errno.EACCES)

    monkeypatch.setattr(atomic_io, "_WINDOWS", True)
    assert atomic_io.is_transient_permission_error(error) is True

    monkeypatch.setattr(atomic_io, "_WINDOWS", False)
    assert atomic_io.is_transient_permission_error(error) is False
    assert atomic_io.is_transient_permission_error(OSError("not a permission error")) is False


def test_winerror_codes_are_recognized_on_every_platform() -> None:
    assert atomic_io.is_transient_permission_error(_permission_error(winerror=5)) is True
    assert atomic_io.is_transient_permission_error(_permission_error(winerror=32)) is True
    assert atomic_io.is_transient_permission_error(
        _permission_error(winerror=87, errno_value=errno.ENOENT),
    ) is False


def test_atomic_write_text_replaces_content_and_leaves_no_temp_file(tmp_path: Path) -> None:
    target = tmp_path / "document.txt"
    target.write_text("old content", encoding="utf-8")

    left: list[float] = []
    atomic_io.atomic_write_text(target, "new content", sleep=left.append)

    assert target.read_text(encoding="utf-8") == "new content"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []
    assert left == []
    if os.name != "nt":
        assert (target.stat().st_mode & 0o777) == 0o600


def test_atomic_write_bytes_creates_parents_when_requested(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "deeper" / "payload.bin"

    atomic_io.atomic_write_bytes(
        target, b"\x00binary\xff", create_parents=True, sleep=lambda _delay: None,
    )

    assert target.read_bytes() == b"\x00binary\xff"


def test_atomic_write_failure_keeps_original_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "keep.txt"
    target.write_text("original", encoding="utf-8")

    def refuse_replace(*_args, **_kwargs) -> None:
        raise _permission_error(winerror=5)

    monkeypatch.setattr(atomic_io, "atomic_replace", refuse_replace)

    with pytest.raises(PermissionError):
        atomic_io.atomic_write_text(target, "replacement", sleep=lambda _delay: None)

    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_write_text_forwards_injected_sleep_through_real_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "retried.txt"
    sleeps: list[float] = []
    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(source, destination, *, sleep=atomic_io.time.sleep) -> None:
        def operation() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise _permission_error(winerror=5)
            real_replace(source, destination)

        atomic_io.retry_replace(operation, sleep=sleep)

    monkeypatch.setattr(atomic_io, "atomic_replace", flaky_replace)

    atomic_io.atomic_write_text(target, "after retry", sleep=sleeps.append)

    assert target.read_text(encoding="utf-8") == "after retry"
    assert calls["n"] == 2
    assert sleeps == [0.010]
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_credential_store_retry_delegates_to_atomic_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []

    def fake_retry(operation, *, sleep=atomic_io.time.sleep) -> None:
        seen.append(operation)

    monkeypatch.setattr(atomic_io, "retry_replace", fake_retry)
    credential_store._replace_with_retry("temp-path", "final-path")

    assert len(seen) == 1


def test_credential_store_replace_retries_winerror_32(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(atomic_io, "RETRY_DELAYS", (0.0, 0.0, 0.0, 0.0, 0.0))
    calls: list[tuple[str, str]] = []

    def flaky_replace(source: str, destination: str) -> None:
        calls.append((source, destination))
        if len(calls) < 4:
            raise _permission_error(winerror=32)

    monkeypatch.setattr(credential_store, "_replace", flaky_replace)
    credential_store._replace_with_retry("temp-path", "final-path")

    assert calls == [
        ("temp-path", "final-path"),
        ("temp-path", "final-path"),
        ("temp-path", "final-path"),
        ("temp-path", "final-path"),
    ]


def test_build_approval_write_uses_atomic_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Path, Path]] = []
    real_replace = atomic_io.atomic_replace

    def spy_replace(source, destination, **kwargs) -> None:
        seen.append((Path(source), Path(destination)))
        real_replace(source, destination, **kwargs)

    monkeypatch.setattr(atomic_io, "atomic_replace", spy_replace)
    policy = BuildApprovalPolicy(tmp_path)

    policy._write_atomic({"allowBuilds": {"scripted-plugin": True}})

    assert len(seen) == 1
    source, destination = seen[0]
    assert destination == policy.path
    assert source.parent == tmp_path
    assert policy.path.exists()
    assert "scripted-plugin" in policy.path.read_text(encoding="utf-8")
    assert list(tmp_path.glob("*.tmp")) == []