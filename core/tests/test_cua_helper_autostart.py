"""CUA helper first-use lifecycle: bundled install, auto-start, honest capabilities."""
from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from atlas.cua import HelperLifecycle
from atlas.cua.capabilities import cua_capabilities
from atlas.cua.helper_lifecycle import (
    platform_signature_capabilities,
    windows_authenticode_verifier,
)

pytestmark = pytest.mark.unit


class FakeProcess:
    def __init__(self, pid: int = 6100) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.terminated = True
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


def _generate_ed25519() -> tuple[Any, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private, public_pem


def test_auto_ensure_installs_newest_signed_bundle_and_starts_it(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    private, public_pem = _generate_ed25519()
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        process_table=lambda: [],
        spawn=lambda command, *, cwd, env: FakeProcess(),
    )
    bundle_dir = tmp_path / "helper" / "bundles"
    archive = _make_zip(bundle_dir / "atlas-cua-helper-1.2.0.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    (bundle_dir / f"{archive.name}.manifest.json").write_text(json.dumps({
        "version": "1.2.0",
        "archive_sha256": _sha256(archive),
        "executable": "helper.exe",
        "public_key": public_pem,
        "signature": signature,
        "health": {},
    }), encoding="utf-8")

    result = lifecycle.auto_ensure()

    assert result["ok"] is True
    assert result["source"] == "bundle"
    assert result["auto_started"] is True
    assert result["healthy"] is True
    assert result["version"] == "1.2.0"
    assert result["signature_state"] == "verified"


def test_auto_ensure_reports_no_bundle_and_never_runs_unverified_helper(tmp_path: Path) -> None:
    lifecycle = HelperLifecycle(tmp_path / "helper", process_table=lambda: [], spawn=lambda **_: FakeProcess())
    empty = lifecycle.auto_ensure()
    assert empty["installed"] is False
    assert empty["source"] == "no_bundle"
    assert empty["auto_started"] is False

    archive = _make_zip(tmp_path / "helper" / "bundles" / "unsigned.zip", {"helper.exe": b"binary"})
    (archive.with_name(f"{archive.name}.manifest.json")).write_text(json.dumps({
        "version": "1.0.0", "archive_sha256": _sha256(archive), "executable": "helper.exe",
    }), encoding="utf-8")
    unverified = lifecycle.auto_ensure()
    assert unverified["installed"] is True
    assert unverified["source"] == "bundle"
    assert unverified["auto_started"] is False
    assert unverified["failure_kind"] == "unverified"


def test_capabilities_treats_only_pinned_verified_helper_as_official() -> None:
    class FakeLifecycle:
        def __init__(self, status: dict[str, Any]) -> None:
            self._status = status

        def status(self) -> dict[str, Any]:
            return dict(self._status)

    pinned = cua_capabilities(helper_lifecycle=FakeLifecycle({
        "installed": True, "verified": True, "running": True, "healthy": True,
        "signature_state": "verified", "signature_key_source": "pinned:release",
    }))
    assert pinned["official_helper"] is True
    assert pinned["helper"]["official"] is True

    manifest_signed = cua_capabilities(helper_lifecycle=FakeLifecycle({
        "installed": True, "verified": True, "running": True, "healthy": True,
        "signature_state": "verified", "signature_key_source": "manifest",
    }))
    assert manifest_signed["official_helper"] is False


async def test_helper_status_auto_start_reports_official_flag(tmp_path: Path) -> None:
    from atlas.api.computer_router import router

    class FakeLifecycle:
        def status(self) -> dict[str, Any]:
            return {"installed": True, "verified": True, "running": True, "healthy": True,
                    "signature_state": "verified", "signature_key_source": "pinned:release"}

        def auto_ensure(self) -> dict[str, Any]:
            return {**self.status(), "source": "installed", "auto_started": True}

    app = FastAPI()
    app.include_router(router)
    app.state.cua_helper_lifecycle = FakeLifecycle()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/computer/helper/status?auto_start=true")
    payload = response.json()
    assert response.status_code == 200
    assert payload["auto_started"] is True
    assert payload["official_helper"] is True


def _install_signed_helper(tmp_path: Path, lifecycle: HelperLifecycle) -> None:
    private, public_pem = _generate_ed25519()
    bundle_dir = tmp_path / "helper" / "bundles"
    archive = _make_zip(bundle_dir / "atlas-cua-helper-2.0.0.zip", {"helper.exe": b"binary"})
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    (bundle_dir / f"{archive.name}.manifest.json").write_text(json.dumps({
        "version": "2.0.0",
        "archive_sha256": _sha256(archive),
        "executable": "helper.exe",
        "public_key": public_pem,
        "signature": signature,
        "team_id": "TEAM123456",
        "health": {},
    }), encoding="utf-8")


def test_platform_signature_gate_refuses_launch_before_spawn(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    spawned: list[list[str]] = []

    def spawn(command, *, cwd, env):
        spawned.append(command)
        return FakeProcess()

    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        process_table=lambda: [],
        spawn=spawn,
        platform_verifier=lambda executable, manifest: (False, "codesign: invalid signature"),
        require_platform_signature=True,
    )
    _install_signed_helper(tmp_path, lifecycle)
    result = lifecycle.auto_ensure()
    assert result["auto_started"] is False
    assert result["failure_kind"] == "signature_invalid"
    assert "codesign" in result["detail"]
    assert spawned == []
    signature = result["platform_signature"]
    assert signature["required"] is True
    assert signature["verified"] is False
    assert signature["detail"] == "codesign: invalid signature"
    assert signature["state"] == "failed"
    assert signature["kind"] in {"codesign", "authenticode", "unsupported"}


def test_platform_signature_gate_allows_injected_verified_helper(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    spawned: list[list[str]] = []

    def spawn(command, *, cwd, env):
        spawned.append(command)
        return FakeProcess()

    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        process_table=lambda: [],
        spawn=spawn,
        health_probe=lambda process, spec: True,
        platform_verifier=lambda executable, manifest: (True, "codesign+spctl verified"),
        require_platform_signature=True,
    )
    _install_signed_helper(tmp_path, lifecycle)
    result = lifecycle.auto_ensure()
    assert result["auto_started"] is True
    assert result["healthy"] is True
    assert result["platform_signature"]["verified"] is True
    assert spawned
    assert result["broker"]["token_outstanding"] is True


def test_windows_authenticode_seam_requires_valid_signature_and_pinned_signer(tmp_path: Path) -> None:
    executable = tmp_path / "helper.exe"
    executable.write_bytes(b"binary")

    def runner_ok(command):
        assert command[0]
        return 0, json.dumps({
            "Status": "Valid", "StatusMessage": "Signature verified",
            "Thumbprint": "AABBCCDD", "Subject": "CN=Atlas Releases, O=Atlas",
        })

    verified, detail = windows_authenticode_verifier(
        executable, {"authenticode_thumbprint": "aa bb cc dd"}, runner=runner_ok,
    )
    assert verified is True
    assert "AABBCCDD" in detail

    subject_ok, _ = windows_authenticode_verifier(
        executable, {"authenticode_subject": "CN=Atlas Releases"}, runner=runner_ok,
    )
    assert subject_ok is True

    assert windows_authenticode_verifier(executable, {}, runner=runner_ok)[0] is False
    mismatch, reason = windows_authenticode_verifier(
        executable, {"authenticode_thumbprint": "00112233"}, runner=runner_ok,
    )
    assert mismatch is False
    assert "thumbprint" in reason
    invalid, reason = windows_authenticode_verifier(
        executable, {"authenticode_thumbprint": "AABBCCDD"},
        runner=lambda command: (0, json.dumps({"Status": "HashMismatch", "StatusMessage": "bad"})),
    )
    assert invalid is False
    assert "HashMismatch" in reason


def test_missing_helper_build_has_an_explicit_state_machine(tmp_path: Path) -> None:
    lifecycle = HelperLifecycle(
        tmp_path / "helper", process_table=lambda: [], spawn=lambda **_: FakeProcess(),
    )
    status = lifecycle.status()
    assert status["lifecycle_state"] == "build_missing"
    assert status["build"]["present"] is False
    assert status["build"]["blockers"] == ["no_signed_helper_build"]
    assert "no_signed_helper_build" in status["external_blockers"]
    assert status["allowed_actions"] == ["provide_signed_build"]
    assert status["platform_signature"]["state"] == "not_checked"

    ensured = lifecycle.auto_ensure()
    assert ensured["source"] == "no_bundle"
    assert ensured["lifecycle_state"] == "build_missing"
    assert ensured["auto_started"] is False
    assert ensured["build"]["present"] is False

    # Once a bundle exists (even unsigned) the state names it without pretending
    # it is runnable.
    bundle = tmp_path / "helper" / "bundles"
    archive = _make_zip(bundle / "unsigned.zip", {"helper.exe": b"binary"})
    (bundle / f"{archive.name}.manifest.json").write_text(json.dumps({
        "version": "1.0.0", "archive_sha256": _sha256(archive), "executable": "helper.exe",
    }), encoding="utf-8")
    status = lifecycle.status()
    assert status["lifecycle_state"] == "build_available"
    assert status["build"]["present"] is True
    assert status["build"]["signed"] is False
    assert "unsigned_helper_build" in status["external_blockers"]
    assert status["allowed_actions"] == ["install_bundle"]


def test_unverified_install_reports_full_state_and_blockers(tmp_path: Path) -> None:
    lifecycle = HelperLifecycle(
        tmp_path / "helper", process_table=lambda: [], spawn=lambda **_: FakeProcess(),
    )
    archive = _make_zip(tmp_path / "helper.zip", {"helper.exe": b"binary"})
    lifecycle.install(archive, manifest={
        "version": "1.0.0", "archive_sha256": _sha256(archive), "executable": "helper.exe",
    })
    status = lifecycle.status()
    assert status["lifecycle_state"] == "installed_unverified"
    assert status["verified"] is False
    assert "helper_signature_unverified" in status["external_blockers"]
    assert status["allowed_actions"] == ["install_signed_build", "rollback"]
    ensured = lifecycle.ensure()
    assert ensured["failure_kind"] == "unverified"
    assert ensured["lifecycle_state"] == "installed_unverified"


def test_platform_signature_requirements_are_advertised() -> None:
    capabilities = platform_signature_capabilities()
    assert capabilities["kind"] in {"codesign", "authenticode", "unsupported"}
    assert isinstance(capabilities["available"], bool)
    if capabilities["kind"] == "authenticode":
        assert capabilities["pin_field"] == "authenticode_thumbprint"


def test_succeeded_helper_reports_running_healthy_and_platform_status(tmp_path: Path) -> None:
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        process_table=lambda: [],
        spawn=lambda *args, **kwargs: FakeProcess(),
        health_probe=lambda process, spec: True,
        platform_verifier=lambda executable, manifest: (True, "authenticode verified"),
        require_platform_signature=True,
    )
    _install_signed_helper(tmp_path, lifecycle)
    result = lifecycle.auto_ensure()
    assert result["lifecycle_state"] == "running_healthy"
    assert result["allowed_actions"] == ["stop", "rollback"]
    assert result["platform_signature"] == {
        "required": True,
        "verified": True,
        "detail": "authenticode verified",
        "kind": platform_signature_capabilities()["kind"],
        "available": platform_signature_capabilities()["available"],
        "pin_field": platform_signature_capabilities()["pin_field"],
        "state": "verified",
    }
