"""CUA helper lifecycle: install validation, versioning, health and reaping.

All tests are ``unit``: archives live in ``tmp_path``, processes are fakes with
an injectable process table/terminator, and no real helper binary exists.  The
one local HTTP probe binds ``127.0.0.1`` for the duration of a test only.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import atlas.config
from atlas.cua import (
    HELPER_ARCHIVE_TOO_LARGE,
    HELPER_HASH_MISMATCH,
    HELPER_INSTALLATION_CORRUPT,
    HELPER_NOT_INSTALLED,
    HELPER_PATH_TRAVERSAL,
    HELPER_SIGNATURE_INVALID,
    HELPER_UNVERIFIED,
    HelperLifecycle,
    HelperLifecycleError,
    HelperManifest,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fakes and fixtures
# ---------------------------------------------------------------------------
class FakeProcess:
    """Subprocess-shaped fake; terminating it makes ``poll`` return 0."""

    def __init__(
        self,
        pid: int = 4200,
        *,
        stdin: Any = None,
        stdout: Any = None,
    ) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.stdin = stdin
        self.stdout = stdout

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = 137

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode if self.returncode is not None else 0


def _make_zip(path: Path, members: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(
    archive: Path,
    *,
    version: str = "1.0.0",
    **overrides: Any,
) -> HelperManifest:
    values: dict[str, Any] = {
        "version": version,
        "archive_sha256": _sha256(archive),
        "executable": "helper.exe",
        "health": {},
    }
    values.update(overrides)
    return HelperManifest(**values)


def _write_manifest_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _lifecycle(tmp_path: Path, **kwargs: Any) -> HelperLifecycle:
    kwargs.setdefault("process_table", lambda: [])
    return HelperLifecycle(tmp_path / "helper", **kwargs)


def _generate_ed25519() -> tuple[Any, str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private, private_pem, public_pem


# ---------------------------------------------------------------------------
# Install validation
# ---------------------------------------------------------------------------
def test_install_valid_unsigned_archive_reports_unverified(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper-1.0.0.zip", {"helper.exe": b"binary"})

    result = lifecycle.install(archive, manifest=_manifest(archive))

    assert result["ok"] is True
    assert result["installed"] is True
    assert result["current"] == "1.0.0"
    assert result["version"] == "1.0.0"
    assert result["signature_state"] == HELPER_UNVERIFIED
    assert result["warnings"]
    assert (tmp_path / "helper" / "1.0.0" / "helper.exe").read_bytes() == b"binary"

    status = lifecycle.status()
    assert status["installed"] is True
    assert status["current"] == "1.0.0"
    assert status["healthy"] is False
    assert status["failure_kind"] == HELPER_UNVERIFIED
    assert status["installed_versions"] == ["1.0.0"]
    assert status["verified"] is False


@pytest.mark.parametrize(
    "member",
    [
        "../evil.txt",
        "/absolute.txt",
        "C:/evil.txt",
        "safe/../../evil.txt",
        "..\\evil.txt",
    ],
)
def test_install_rejects_path_traversal(tmp_path: Path, member: str) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "traversal.zip", {member: b"evil"})

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=_manifest(archive))

    assert exc.value.failure_kind == HELPER_PATH_TRAVERSAL
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "helper" / "1.0.0").exists()
    assert lifecycle.status()["installed"] is False
    assert list((tmp_path / "helper").glob(".staging-*")) == []


def test_install_rejects_archive_with_symbolic_link(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive_path = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        link = zipfile.ZipInfo("helper.exe")
        link.external_attr = (0o120777 << 16)
        archive.writestr(link, b"/etc/passwd")

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive_path, manifest=_manifest(archive_path))

    assert exc.value.failure_kind == HELPER_PATH_TRAVERSAL


def test_install_rejects_hash_mismatch(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    manifest = _manifest(archive, archive_sha256="0" * 64)

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=manifest)

    assert exc.value.failure_kind == HELPER_HASH_MISMATCH
    assert lifecycle.status()["installed"] is False
    assert not (tmp_path / "helper" / "1.0.0").exists()


def test_install_rejects_invalid_expected_hash_string(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    manifest = _manifest(archive, archive_sha256="not-a-hash")

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=manifest)

    assert exc.value.failure_kind == HELPER_HASH_MISMATCH
    assert lifecycle.status()["installed"] is False


def test_install_rejects_oversized_archive(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"0123456789"})
    manifest = _manifest(archive, max_archive_bytes=10)

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=manifest)

    assert exc.value.failure_kind == HELPER_ARCHIVE_TOO_LARGE
    assert lifecycle.status()["installed"] is False


def test_install_rejects_archive_outside_allowed_root(tmp_path: Path) -> None:
    archive = _make_zip(tmp_path / "outside" / "helper.zip", {"helper.exe": b"x"})
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        archive_root=tmp_path / "allowed",
        process_table=lambda: [],
    )

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=_manifest(archive))

    assert exc.value.failure_kind == "outside_allowed_root"
    assert lifecycle.status()["installed"] is False


def test_unsigned_install_fails_closed_without_spawning(tmp_path: Path) -> None:
    spawned: list[dict[str, Any]] = []

    def spawn(command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        spawned.append({"command": command, "cwd": cwd, "env": env})
        return FakeProcess()

    lifecycle = _lifecycle(tmp_path, spawn=spawn)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest=_manifest(archive))

    result = lifecycle.ensure()

    assert spawned == []
    assert result["healthy"] is False
    assert result["failure_kind"] == HELPER_UNVERIFIED
    assert result["started"] is not True
    status = lifecycle.status()
    assert status["failure_kind"] == HELPER_UNVERIFIED
    assert status["running"] is False


def test_signature_verification_rejects_bad_signature(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    _, _, public_pem = _generate_ed25519()
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    manifest = _manifest(
        archive,
        public_key=public_pem,
        signature=base64.b64encode(b"not a signature").decode("ascii"),
    )

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.install(archive, manifest=manifest)

    assert exc.value.failure_kind == HELPER_SIGNATURE_INVALID
    assert lifecycle.status()["installed"] is False


def test_signature_verification_accepts_valid_archive_signature(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    manifest = _manifest(archive, public_key=public_pem, signature=signature)

    result = lifecycle.install(archive, manifest=manifest)

    assert result["signature_state"] == "verified"
    assert result["signature_key_source"] == "manifest"
    assert result["verified"] is True


def test_pinned_public_key_is_preferred_over_manifest_key(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    pinned_private, _, pinned_public = _generate_ed25519()
    _, _, manifest_public = _generate_ed25519()
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(pinned_private.sign(archive.read_bytes())).decode("ascii")
    manifest = _manifest(archive, public_key=manifest_public, signature=signature)

    result = _lifecycle(
        tmp_path,
        trusted_public_key=pinned_public,
    ).install(archive, manifest=manifest)

    assert result["signature_state"] == "verified"
    assert result["signature_key_source"].startswith("pinned:")


# ---------------------------------------------------------------------------
# Ensure / health / stop
# ---------------------------------------------------------------------------
def test_signed_helper_starts_with_version_isolation_and_stops(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    spawned: list[dict[str, Any]] = []

    def spawn(command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        process = FakeProcess(pid=5001)
        spawned.append({"command": command, "cwd": cwd, "env": env, "process": process})
        return process

    lifecycle = _lifecycle(tmp_path, spawn=spawn)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    lifecycle.install(
        archive,
        manifest=_manifest(archive, public_key=public_pem, signature=signature),
    )

    result = lifecycle.ensure()

    assert result["healthy"] is True
    assert result["ok"] is True
    assert result["running"] is True
    assert result["pid"] == 5001
    assert result["started"] is True
    call = spawned[0]
    assert call["cwd"] == str(tmp_path / "helper" / "1.0.0")
    assert call["env"]["ATLAS_CUA_HELPER_ID"] == "atlas-cua-helper"
    assert call["env"]["ATLAS_CUA_HELPER_VERSION"] == "1.0.0"
    assert "--atlas-cua-helper-id=atlas-cua-helper" in call["command"]
    assert "--atlas-cua-helper-version=1.0.0" in call["command"]
    assert call["process"].terminated is False

    assert lifecycle.ensure()["started"] is False
    assert len(spawned) == 1

    stopped = lifecycle.stop()
    assert stopped["stopped"] is True
    assert stopped["stopped_pids"] == [5001]
    assert spawned[0]["process"].terminated is True
    status = lifecycle.status()
    assert status["healthy"] is False
    assert status["running"] is False
    assert status["failure_kind"] == "not_started"


def test_ensure_reaps_marked_other_version_before_starting(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    spawned: list[list[str]] = []
    terminated: list[int] = []
    old_process = [
        {
            "pid": 6001,
            "exe": str(tmp_path / "helper" / "1.0.0" / "helper.exe"),
            "cmdline": [
                "helper.exe",
                "--atlas-cua-helper-id=atlas-cua-helper",
                "--atlas-cua-helper-version=1.0.0",
            ],
        }
    ]

    def spawn(command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        spawned.append(command)
        return FakeProcess(pid=6002)

    def terminate(pid: int) -> bool:
        terminated.append(pid)
        return True

    lifecycle = _lifecycle(
        tmp_path,
        spawn=spawn,
        process_table=lambda: old_process,
        terminate_process=terminate,
    )
    for version in ("1.0.0", "2.0.0"):
        archive = _make_zip(
            tmp_path / f"{version}.zip", {"helper.exe": version.encode()},
        )
        signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
        lifecycle.install(
            archive,
            manifest=_manifest(
                archive, version=version, public_key=public_pem, signature=signature,
            ),
        )

    result = lifecycle.ensure()

    assert terminated == [6001]
    assert result["healthy"] is True
    assert result["current"] == "2.0.0"
    assert "--atlas-cua-helper-version=2.0.0" in spawned[0]


def test_ensure_fails_closed_when_old_version_cannot_stop(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    spawned: list[list[str]] = []
    old_process = [
        {
            "pid": 6101,
            "cmdline": [
                "helper.exe",
                "--atlas-cua-helper-id=atlas-cua-helper",
                "--atlas-cua-helper-version=1.0.0",
            ],
        }
    ]
    lifecycle = _lifecycle(
        tmp_path,
        spawn=lambda command, *, cwd, env: spawned.append(command) or FakeProcess(),
        process_table=lambda: old_process,
        terminate_process=lambda pid: False,
    )
    for version in ("1.0.0", "2.0.0"):
        archive = _make_zip(
            tmp_path / f"{version}.zip", {"helper.exe": version.encode()},
        )
        signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
        lifecycle.install(
            archive,
            manifest=_manifest(
                archive, version=version, public_key=public_pem, signature=signature,
            ),
        )

    result = lifecycle.ensure()

    assert result["failure_kind"] == "version_conflict"
    assert spawned == []


def test_ensure_uses_stdio_health_probe(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    stdin = io.BytesIO()
    stdout = io.BytesIO(b"pong\n")

    def spawn(command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        return FakeProcess(pid=5002, stdin=stdin, stdout=stdout)

    lifecycle = _lifecycle(tmp_path, spawn=spawn)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    lifecycle.install(
        archive,
        manifest=_manifest(
            archive,
            public_key=public_pem,
            signature=signature,
            health={"mode": "stdio", "request": "ping\n", "expect": "pong"},
        ),
    )

    result = lifecycle.ensure()

    assert result["healthy"] is True
    assert stdin.getvalue().startswith(b"ping")


def test_ensure_uses_http_health_probe(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        private, _, public_pem = _generate_ed25519()
        lifecycle = _lifecycle(
            tmp_path, spawn=lambda command, *, cwd, env: FakeProcess(pid=5003),
        )
        archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
        signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
        port = server.server_address[1]
        lifecycle.install(
            archive,
            manifest=_manifest(
                archive,
                public_key=public_pem,
                signature=signature,
                health={
                    "mode": "http",
                    "url": f"http://127.0.0.1:{port}/health",
                    "timeout_seconds": 0.5,
                },
            ),
        )

        result = lifecycle.ensure()

        assert result["healthy"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ensure_reports_health_failure_and_terminates(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, _, public_pem = _generate_ed25519()
    process = FakeProcess(pid=5004)

    lifecycle = _lifecycle(
        tmp_path,
        spawn=lambda command, *, cwd, env: process,
        health_probe=lambda proc, spec: False,
        startup_timeout=0.05,
    )
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    lifecycle.install(
        archive,
        manifest=_manifest(archive, public_key=public_pem, signature=signature),
    )

    result = lifecycle.ensure()

    assert result["healthy"] is False
    assert result["failure_kind"] == "health_check_failed"
    assert process.terminated is True
    assert lifecycle.status()["running"] is False


# ---------------------------------------------------------------------------
# Version switching / rollback
# ---------------------------------------------------------------------------
def test_version_switch_and_rollback(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    first = _make_zip(tmp_path / "v1.zip", {"helper.exe": b"one"})
    second = _make_zip(tmp_path / "v2.zip", {"helper.exe": b"two"})
    lifecycle.install(first, manifest=_manifest(first, version="1.0.0"))
    lifecycle.install(second, manifest=_manifest(second, version="2.0.0"))

    status = lifecycle.status()
    assert status["current"] == "2.0.0"
    assert status["installed_versions"] == ["1.0.0", "2.0.0"]
    assert (tmp_path / "helper" / "1.0.0" / "helper.exe").read_bytes() == b"one"

    rolled_back = lifecycle.rollback()
    assert rolled_back["ok"] is True
    assert rolled_back["rolled_back"] is True
    assert rolled_back["version"] == "1.0.0"
    assert rolled_back["previous_version"] == "2.0.0"
    assert lifecycle.status()["current"] == "1.0.0"
    assert (tmp_path / "helper" / "2.0.0" / "helper.exe").read_bytes() == b"two"

    rolled_forward = lifecycle.rollback()
    assert rolled_forward["version"] == "2.0.0"
    assert rolled_forward["previous_version"] == "1.0.0"


def test_rollback_to_missing_version_fails_explicitly(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest=_manifest(archive))

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.rollback("9.9.9")

    assert exc.value.failure_kind == "no_previous_version"
    assert lifecycle.status()["current"] == "1.0.0"


def test_rollback_without_history_fails(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest=_manifest(archive))

    with pytest.raises(HelperLifecycleError) as exc:
        lifecycle.rollback()

    assert exc.value.failure_kind == "no_previous_version"


def test_reinstall_same_version_replaces_files(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    first = _make_zip(tmp_path / "one.zip", {"helper.exe": b"old"})
    second = _make_zip(tmp_path / "two.zip", {"helper.exe": b"new"})
    lifecycle.install(first, manifest=_manifest(first))
    lifecycle.install(second, manifest=_manifest(second))

    assert (tmp_path / "helper" / "1.0.0" / "helper.exe").read_bytes() == b"new"
    status = lifecycle.status()
    assert status["current"] == "1.0.0"
    assert status["installed_versions"] == ["1.0.0"]


# ---------------------------------------------------------------------------
# Orphan reaper
# ---------------------------------------------------------------------------
def test_orphan_reaper_kills_only_marked_stale_processes(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    first = _make_zip(tmp_path / "v1.zip", {"helper.exe": b"one"})
    second = _make_zip(tmp_path / "v2.zip", {"helper.exe": b"two"})
    lifecycle.install(first, manifest=_manifest(first, version="1.0.0"))
    lifecycle.install(second, manifest=_manifest(second, version="2.0.0"))
    root = tmp_path / "helper"
    (root / "0.0.1-orphan").mkdir()
    (root / ".staging-dead").mkdir()
    (root / "keep me").mkdir()
    terminated: list[int] = []

    def process_table() -> list[dict[str, Any]]:
        return [
            {
                "pid": 700,
                "exe": str(root / "1.0.0" / "helper.exe"),
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=atlas-cua-helper",
                    "--atlas-cua-helper-version=1.0.0",
                ],
            },
            {
                "pid": 701,
                "exe": str(root / "2.0.0" / "helper.exe"),
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=atlas-cua-helper",
                    "--atlas-cua-helper-version=2.0.0",
                ],
            },
            {
                "pid": 702,
                "exe": str(root / "1.0.0" / "helper.exe"),
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=atlas-cua-helper",
                    "--atlas-cua-helper-version=2.0.0",
                ],
            },
            {
                "pid": 703,
                "exe": str(root / "1.0.0" / "helper.exe"),
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=some-other-helper",
                    "--atlas-cua-helper-version=1.0.0",
                ],
            },
            {
                "pid": 704,
                "exe": str(root / "1.0.0" / "helper.exe"),
                "cmdline": ["helper.exe"],
            },
            {
                "pid": 705,
                "exe": None,
                "cwd": None,
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=atlas-cua-helper",
                    "--atlas-cua-helper-version=2.0.0",
                ],
            },
        ]

    def terminate(pid: int) -> bool:
        terminated.append(pid)
        return True

    result = lifecycle.orphan_reaper(
        process_table=process_table, terminate_process=terminate,
    )

    assert sorted(terminated) == [700, 702]
    assert 701 in result["kept"]
    assert 703 not in terminated
    assert 704 not in terminated
    assert 705 in result["kept"]
    assert (root / "1.0.0").is_dir()
    assert (root / "2.0.0").is_dir()
    assert not (root / "0.0.1-orphan").exists()
    assert not (root / ".staging-dead").exists()
    assert (root / "keep me").is_dir()


def test_orphan_reaper_skips_unmarked_processes_and_keeps_stuck_version(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest=_manifest(archive))
    root = tmp_path / "helper"
    (root / "9.9.9").mkdir()
    terminated: list[int] = []

    def process_table() -> list[dict[str, Any]]:
        return [
            {"pid": 801, "cmdline": ["helper.exe"]},
            {
                "pid": 802,
                "exe": str(root / "9.9.9" / "helper.exe"),
                "cmdline": [
                    "helper.exe",
                    "--atlas-cua-helper-id=atlas-cua-helper",
                    "--atlas-cua-helper-version=9.9.9",
                ],
            },
        ]

    def terminate(pid: int) -> bool:
        terminated.append(pid)
        return False

    result = lifecycle.orphan_reaper(
        process_table=process_table, terminate_process=terminate,
    )

    assert terminated == [802]
    assert (root / "9.9.9").is_dir()
    assert "9.9.9" in result["skipped_dirs"]
    assert 801 not in terminated
    assert result["ok"] is False


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def test_status_without_helper_is_explicit(tmp_path: Path) -> None:
    status = _lifecycle(tmp_path).status()

    assert status["ok"] is False
    assert status["installed"] is False
    assert status["current"] is None
    assert status["version"] is None
    assert status["healthy"] is False
    assert status["failure_kind"] == HELPER_NOT_INSTALLED
    assert status["installed_versions"] == []


def test_status_reports_missing_current_directory(tmp_path: Path) -> None:
    lifecycle = _lifecycle(tmp_path)
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest=_manifest(archive))
    shutil.rmtree(tmp_path / "helper" / "1.0.0")

    status = lifecycle.status()
    assert status["installed"] is True
    assert status["failure_kind"] == HELPER_INSTALLATION_CORRUPT


# ---------------------------------------------------------------------------
# REST router
# ---------------------------------------------------------------------------
def _build_app() -> FastAPI:
    from atlas.api.computer_router import router

    app = FastAPI()
    app.include_router(router)
    return app


async def test_helper_routes_return_explicit_errors_without_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(atlas.config, "DATA_ROOT", tmp_path)
    lifecycle = HelperLifecycle(tmp_path / "helper", process_table=lambda: [])
    app = _build_app()
    app.state.cua_helper_lifecycle = lifecycle

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
    ) as client:
        status = await client.get("/api/computer/helper/status")
        ensure = await client.post("/api/computer/helper/ensure")
        stop = await client.post("/api/computer/helper/stop")

    assert status.status_code == 200
    assert status.json()["installed"] is False
    assert status.json()["failure_kind"] == HELPER_NOT_INSTALLED
    assert ensure.status_code == 409
    assert ensure.json()["detail"]["failure_kind"] == HELPER_NOT_INSTALLED
    assert stop.status_code == 409
    assert stop.json()["detail"]["failure_kind"] == HELPER_NOT_INSTALLED


async def test_helper_router_install_confines_to_data_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(atlas.config, "DATA_ROOT", tmp_path)
    lifecycle = HelperLifecycle(
        tmp_path / "helper", archive_root=tmp_path, process_table=lambda: [],
    )
    app = _build_app()
    app.state.cua_helper_lifecycle = lifecycle
    outside = tmp_path.parent / f"outside-{tmp_path.name}.zip"
    _make_zip(outside, {"helper.exe": b"binary"})

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/computer/helper/install",
            json={"archive_path": str(outside)},
        )

    assert response.status_code == 403
    assert lifecycle.status()["installed"] is False


async def test_helper_router_install_and_unverified_ensure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(atlas.config, "DATA_ROOT", tmp_path)
    spawned: list[Any] = []
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        archive_root=tmp_path,
        process_table=lambda: [],
        spawn=lambda command, *, cwd, env: spawned.append(command) or FakeProcess(),
    )
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    _write_manifest_json(
        tmp_path / "helper.zip.manifest.json",
        {
            "version": "1.0.0",
            "archive_sha256": _sha256(archive),
            "executable": "helper.exe",
        },
    )
    app = _build_app()
    app.state.cua_helper_lifecycle = lifecycle

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
    ) as client:
        installed = await client.post(
            "/api/computer/helper/install",
            json={"archive_path": str(archive)},
        )
        status = await client.get("/api/computer/helper/status")
        ensured = await client.post("/api/computer/helper/ensure")

    assert installed.status_code == 200
    assert installed.json()["installed"] is True
    assert installed.json()["signature_state"] == HELPER_UNVERIFIED
    assert status.status_code == 200
    assert status.json()["current"] == "1.0.0"
    assert ensured.status_code == 409
    assert ensured.json()["detail"]["failure_kind"] == HELPER_UNVERIFIED
    assert spawned == []
