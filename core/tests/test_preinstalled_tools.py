from __future__ import annotations

import asyncio
import json
import os
import threading
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from atlas.tools.preinstalled.catalog import (
    CatalogError,
    PreinstalledToolSpec,
    default_catalog,
    validate_catalog,
)
from atlas.tools.preinstalled.env import (
    agent_environment,
    agent_path_injection,
    agent_path_value,
    installed_path_entries,
)
from atlas.tools.preinstalled.manager import (
    ArchiveSecurityError,
    ChecksumMismatchError,
    DownloadError,
    HttpDownloader,
    PreinstalledToolsManager,
    ToolBusyError,
)

URL = "https://example.invalid/preinstalled/demo.zip"


def _spec(
    version: str = "1.0.0", *, sha256: str | None = None, filename: str = "demo.zip"
) -> PreinstalledToolSpec:
    return PreinstalledToolSpec(
        name="demo",
        display_name="Demo Tool",
        version=version,
        url=URL,
        filename=filename,
        sha256=sha256,
        archive_format="zip",
        executable="bin/demo.exe",
        detect_args=("--version",),
        path_entries=("bin",),
        platforms=("win32", "linux", "darwin"),
        arch="x64",
    )


def _write_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def _tool_zip(tmp_path: Path, version: str, payload: bytes = b"demo") -> Path:
    return _write_zip(
        tmp_path / f"demo-{version}.zip",
        {
            "bin/demo.exe": payload + b"-exe",
            "share/data.txt": f"version={version}".encode(),
        },
    )


class LocalFileDownloader:
    """Test downloader: maps each catalog URL to a local archive file."""

    def __init__(self, sources: dict[str, Path | Exception]) -> None:
        self.sources = sources
        self.calls: list[str] = []

    def download(
        self,
        url: str,
        destination: Path,
        *,
        max_bytes: int,
        timeout: float,
        expected_sha256: str | None = None,
        progress=None,
    ) -> None:
        self.calls.append(url)
        source = self.sources[url]
        if isinstance(source, Exception):
            raise source
        data = source.read_bytes()
        if len(data) > max_bytes:
            raise DownloadError(f"download exceeds {max_bytes} bytes")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        if progress is not None:
            progress(len(data), len(data))


class BlockingDownloader(LocalFileDownloader):
    def __init__(self, sources: dict[str, Path | Exception]) -> None:
        super().__init__(sources)
        self.started = threading.Event()
        self.release = threading.Event()

    def download(self, url: str, destination: Path, **kwargs) -> None:
        self.started.set()
        assert self.release.wait(timeout=10)
        super().download(url, destination, **kwargs)


def _manager(tmp_path: Path, spec: PreinstalledToolSpec, downloader) -> PreinstalledToolsManager:
    return PreinstalledToolsManager(
        tmp_path,
        catalog=[spec],
        downloader=downloader,
        platform="win32",
        arch="x64",
    )


# ---------------------------------------------------------------------------
# Catalog validation
# ---------------------------------------------------------------------------


def test_catalog_validation_accepts_builtin_and_rejects_unsafe_entries() -> None:
    builtin = default_catalog(
        base_url="https://cdn.example.invalid/tools", platform="win32", arch="x64"
    )
    assert {spec.name for spec in builtin} == {
        "python",
        "qpdf",
        "pandoc",
        "poppler",
        "libreoffice",
    }
    assert validate_catalog(builtin) == builtin

    good = _spec()
    assert validate_catalog([good]) == (good,)

    invalid_variants = [
        replace(good, name="../evil"),
        replace(good, version="../1.0"),
        replace(good, url="file:///tmp/demo.zip"),
        replace(good, url="http://example.invalid/demo.zip"),
        replace(good, filename="../demo.zip"),
        replace(good, sha256="not-a-sha"),
        replace(good, executable="../demo.exe"),
        replace(good, path_entries=("bin/../../escape",)),
    ]
    for invalid in invalid_variants:
        with pytest.raises(CatalogError):
            validate_catalog([invalid])

    with pytest.raises(CatalogError):
        validate_catalog([good, replace(good, display_name="Duplicate")])


# ---------------------------------------------------------------------------
# Download / archive integrity
# ---------------------------------------------------------------------------


def test_sha256_failure_rolls_back_and_keeps_existing_install(tmp_path: Path) -> None:
    v1_zip = _tool_zip(tmp_path, "1.0.0", b"v1")
    spec_v1 = _spec("1.0.0")
    manager_v1 = _manager(
        tmp_path,
        spec_v1,
        LocalFileDownloader({URL: v1_zip}),
    )
    assert manager_v1.install("demo")["installed_version"] == "1.0.0"

    v2_zip = _tool_zip(tmp_path, "2.0.0", b"v2")
    spec_v2 = _spec("2.0.0", sha256="0" * 64)
    manager_v2 = _manager(
        tmp_path,
        spec_v2,
        LocalFileDownloader({URL: v2_zip}),
    )
    with pytest.raises(ChecksumMismatchError):
        manager_v2.install("demo")

    snapshot = manager_v2.installed_snapshot("demo")
    assert snapshot is not None and snapshot["version"] == "1.0.0"
    assert (tmp_path / "tools" / "preinstalled" / "demo" / "1.0.0" / "bin" / "demo.exe").is_file()
    assert not (tmp_path / "tools" / "preinstalled" / "demo" / "2.0.0").exists()
    failed = manager_v2.latest_operation("demo")
    assert failed is not None and failed["state"] == "failed" and "SHA-256" in failed["error"]


def test_download_failure_is_explicit_and_preserves_install(tmp_path: Path) -> None:
    v1_zip = _tool_zip(tmp_path, "1.0.0", b"v1")
    manager_v1 = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: v1_zip}))
    manager_v1.install("demo")

    manager_v2 = _manager(
        tmp_path,
        _spec("2.0.0"),
        LocalFileDownloader({URL: DownloadError("网络不可用：连接被拒绝")}),
    )
    with pytest.raises(DownloadError, match="网络不可用"):
        manager_v2.install("demo")
    snapshot = manager_v2.installed_snapshot("demo")
    assert snapshot is not None and snapshot["version"] == "1.0.0"
    assert (tmp_path / "tools" / "preinstalled" / "demo" / "2.0.0").exists() is False
    failed = manager_v2.latest_operation("demo")
    assert failed is not None and failed["state"] == "failed"


def test_http_downloader_rejects_unsafe_scheme_and_network_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from atlas.tools.preinstalled.catalog import CatalogError

    destination = tmp_path / "archive.zip"
    with pytest.raises(CatalogError, match="https"):
        HttpDownloader().download(
            "file:///tmp/demo.zip",
            destination,
            max_bytes=1024,
            timeout=1,
        )

    def offline(*_args, **_kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "stream", offline)
    with pytest.raises(DownloadError, match="网络不可用"):
        HttpDownloader().download(URL, destination, max_bytes=1024, timeout=1)
    assert not destination.exists()


def test_http_downloader_enforces_declared_size_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    class FakeResponse:
        status_code = 200
        headers = {"content-length": "4096"}
        url = httpx.URL(URL)

        def iter_bytes(self, _chunk_size: int):
            yield b"x" * 4096

    class FakeStream:
        def __enter__(self):
            return FakeResponse()

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(httpx, "stream", lambda *_args, **_kwargs: FakeStream())
    destination = tmp_path / "archive.zip"
    with pytest.raises(DownloadError, match="超过限制"):
        HttpDownloader().download(URL, destination, max_bytes=64, timeout=1)
    assert not destination.exists()


def test_zip_path_traversal_is_rejected_without_writing_outside(tmp_path: Path) -> None:
    evil = _write_zip(
        tmp_path / "evil.zip",
        {
            "../escape.txt": b"escaped",
            "bin/demo.exe": b"safe",
        },
    )
    manager = _manager(tmp_path, _spec(), LocalFileDownloader({URL: evil}))
    with pytest.raises(ArchiveSecurityError):
        manager.install("demo")

    assert not (tmp_path / "tools" / "escape.txt").exists()
    assert not (tmp_path / "escape.txt").exists()
    assert manager.tool_status("demo")["status"] == "not-installed"
    assert not (tmp_path / "tools" / "preinstalled" / "demo").exists()


def test_zip_absolute_and_backslash_traversal_members_are_rejected(tmp_path: Path) -> None:
    for member in ("/absolute.txt", "..\\windows-escape.txt"):
        archive = _write_zip(
            tmp_path / f"evil-{abs(hash(member))}.zip",
            {member: b"escaped", "bin/demo.exe": b"safe"},
        )
        manager = _manager(tmp_path, _spec(), LocalFileDownloader({URL: archive}))
        with pytest.raises(ArchiveSecurityError):
            manager.install("demo")


# ---------------------------------------------------------------------------
# Lifecycle and disk usage
# ---------------------------------------------------------------------------


def test_install_upgrade_remove_and_disk_usage(tmp_path: Path) -> None:
    v1_zip = _tool_zip(tmp_path, "1.0.0", b"v1")
    manager = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: v1_zip}))

    status = manager.install("demo")
    assert status["status"] == "installed"
    assert status["installed_version"] == "1.0.0"
    assert status["upgrade_available"] is False
    assert status["disk_bytes"] > 0

    manifest_path = tmp_path / "tools" / "preinstalled" / "demo" / "1.0.0" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "demo"
    assert manifest["version"] == "1.0.0"
    assert manifest["path_entries"] == ["bin"]
    assert Path(manifest["installation_dir"]) == manifest_path.parent

    verified = manager.verify("demo", run_detection=False)
    assert verified["ok"] is True
    assert verified["files_checked"] >= 2

    v2_zip = _tool_zip(tmp_path, "2.0.0", b"v2")
    manager_v2 = _manager(tmp_path, _spec("2.0.0"), LocalFileDownloader({URL: v2_zip}))
    upgraded = manager_v2.install("demo")
    assert upgraded["installed_version"] == "2.0.0"
    assert upgraded["upgrade_available"] is False
    current = json.loads(
        (tmp_path / "tools" / "preinstalled" / "demo" / "current.json").read_text(encoding="utf-8")
    )
    assert current["version"] == "2.0.0"
    assert not (tmp_path / "tools" / "preinstalled" / "demo" / "1.0.0").exists()

    usage = manager_v2.disk_usage()
    assert usage["total_bytes"] > 0
    assert usage["tools"]["demo"] == usage["total_bytes"]

    removed = manager_v2.remove("demo")
    assert removed["status"] == "not-installed"
    assert not (tmp_path / "tools" / "preinstalled" / "demo").exists()
    assert manager_v2.disk_usage()["total_bytes"] == 0


# ---------------------------------------------------------------------------
# PATH injection
# ---------------------------------------------------------------------------


def test_path_injection_prepends_installed_bin_directories(tmp_path: Path) -> None:
    archive = _tool_zip(tmp_path, "1.0.0")
    manager = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: archive}))
    manager.install("demo")

    expected_bin = str(tmp_path / "tools" / "preinstalled" / "demo" / "1.0.0" / "bin")
    entries = installed_path_entries(tmp_path)
    assert entries == [expected_bin]
    assert installed_path_entries(manager) == [expected_bin]

    base = "C:\\Windows\\System32"
    assert agent_path_value(base, data_root=tmp_path) == os.pathsep.join([expected_bin, base])
    assert agent_path_value(base, data_root=manager) == os.pathsep.join([expected_bin, base])
    assert agent_path_injection(data_root=tmp_path)["entries"] == [expected_bin]
    assert agent_environment(base, data_root=tmp_path)["PATH"] == os.pathsep.join(
        [expected_bin, base]
    )

    # Already-present entry is not duplicated.
    assert agent_path_value(os.pathsep.join([expected_bin, base]), data_root=tmp_path) == (
        os.pathsep.join([expected_bin, base])
    )
    assert installed_path_entries(tmp_path / "missing") == []


# ---------------------------------------------------------------------------
# Progress and concurrency
# ---------------------------------------------------------------------------


def test_install_emits_progress_events(tmp_path: Path) -> None:
    archive = _tool_zip(tmp_path, "1.0.0")
    manager = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: archive}))
    events: list[dict[str, object]] = []
    manager.add_progress_listener(events.append)
    manager.install("demo")

    phases = [event.get("phase") for event in events]
    assert "downloading" in phases
    assert "verifying" in phases
    assert "extracting" in phases
    assert any(event.get("state") == "succeeded" for event in events)
    assert manager.latest_operation("demo")["state"] == "succeeded"


def test_concurrent_install_is_mutually_exclusive(tmp_path: Path) -> None:
    archive = _tool_zip(tmp_path, "1.0.0")
    downloader = BlockingDownloader({URL: archive})
    manager = _manager(tmp_path, _spec("1.0.0"), downloader)

    outcomes: list[BaseException | None] = []

    def first_install() -> None:
        try:
            manager.install("demo")
            outcomes.append(None)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            outcomes.append(exc)

    worker = threading.Thread(target=first_install, name="preinstalled-install")
    worker.start()
    assert downloader.started.wait(timeout=10), "first install never reached the downloader"

    with pytest.raises(ToolBusyError):
        manager.install("demo")

    downloader.release.set()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert outcomes == [None]
    assert manager.installed_snapshot("demo") is not None
    assert manager.tool_status("demo")["installed_version"] == "1.0.0"


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


def test_api_lists_tools_and_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api import tools_router

    archive = _tool_zip(tmp_path, "1.0.0")
    manager = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: archive}))
    manager.install("demo")
    monkeypatch.setattr(tools_router, "_get_preinstalled_manager", lambda: manager)
    monkeypatch.setattr(tools_router, "_preinstalled_data_root", lambda: tmp_path)

    app = FastAPI()
    app.include_router(tools_router.router)
    client = TestClient(app)

    listing = client.get("/api/tools/preinstalled")
    assert listing.status_code == 200
    payload = listing.json()
    assert [tool["name"] for tool in payload["tools"]] == ["demo"]
    assert payload["tools"][0]["installed_version"] == "1.0.0"
    assert payload["agent_path"]["entries"]

    disk = client.get("/api/tools/preinstalled/disk")
    assert disk.status_code == 200
    assert disk.json()["tools"]["demo"] > 0

    operation = client.get("/api/tools/preinstalled/operations/not-found")
    assert operation.status_code == 404


@pytest.mark.asyncio
async def test_api_install_runs_in_background_and_reports_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from atlas.api import tools_router

    archive = _tool_zip(tmp_path, "1.0.0")
    manager = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: archive}))
    monkeypatch.setattr(tools_router, "_get_preinstalled_manager", lambda: manager)
    monkeypatch.setattr(tools_router, "_preinstalled_data_root", lambda: tmp_path)

    response = await tools_router.install_preinstalled_tool("demo")
    assert response["operation"]["state"] == "queued"
    operation_id = response["operation"]["operation_id"]

    for _ in range(200):
        await asyncio.sleep(0.02)
        operation = manager.get_operation(operation_id)
        if operation is not None and operation["state"] not in {"queued", "running"}:
            break
    else:
        pytest.fail("background install did not finish")

    assert operation is not None
    assert operation["state"] == "succeeded"
    assert manager.installed_snapshot("demo")["version"] == "1.0.0"


def test_auto_install_preference_persists_in_user_settings(tmp_path: Path) -> None:
    manager = PreinstalledToolsManager(tmp_path, catalog=[], platform="win32")
    assert manager.auto_install_enabled() is False
    manager.set_auto_install(True)
    assert manager.auto_install_enabled() is True
    reloaded = PreinstalledToolsManager(tmp_path, catalog=[], platform="win32")
    assert reloaded.auto_install_enabled() is True
    settings = json.loads((tmp_path / "data" / "user-settings.json").read_text(encoding="utf-8"))
    assert settings["preinstalled_tools"]["auto_install"] is True


def test_publication_failure_rolls_back_to_previous_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.tools.preinstalled.manager as manager_module

    v1_zip = _tool_zip(tmp_path, "1.0.0", b"v1")
    manager_v1 = _manager(tmp_path, _spec("1.0.0"), LocalFileDownloader({URL: v1_zip}))
    manager_v1.install("demo")

    v2_zip = _tool_zip(tmp_path, "2.0.0", b"v2")
    manager_v2 = _manager(tmp_path, _spec("2.0.0"), LocalFileDownloader({URL: v2_zip}))
    original = manager_module.atomic_write_text

    def fail_current(path, text, **kwargs):
        if Path(path).name == "current.json":
            raise OSError("disk full while publishing")
        return original(path, text, **kwargs)

    monkeypatch.setattr(manager_module, "atomic_write_text", fail_current)
    with pytest.raises(OSError, match="disk full"):
        manager_v2.install("demo")

    snapshot = manager_v2.installed_snapshot("demo")
    assert snapshot is not None and snapshot["version"] == "1.0.0"
    tool_root = tmp_path / "tools" / "preinstalled" / "demo"
    assert not (tool_root / "2.0.0").exists()
    current = json.loads((tool_root / "current.json").read_text(encoding="utf-8"))
    assert current["version"] == "1.0.0"
    failed = manager_v2.latest_operation("demo")
    assert failed is not None and failed["state"] == "failed"
