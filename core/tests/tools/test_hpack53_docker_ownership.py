"""HPACK-53: Docker root-file reclaim argv / record bookkeeping / privilege strip."""

import os
import shutil
import stat

import pytest

from atlas.engine.tools.environments.docker_ownership import (
    RECLAIM_RECORD,
    clear_reclaim_paths,
    load_reclaim_paths,
    reclaim_argv,
    reclaim_ownership,
    record_reclaim_paths,
    strip_sandbox_privileges,
)


@pytest.mark.unit
def test_reclaim_argv_is_a_confined_throwaway_chown() -> None:
    argv = reclaim_argv(
        "abc123", "atlas/sandbox:latest", ["/workspace/a", "/workspace/b"], 1000, 1000,
    )
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--volumes-from") + 1] == "abc123"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    caps = [argv[index + 1] for index, token in enumerate(argv[:-1]) if token == "--cap-add"]
    assert caps == ["CHOWN", "DAC_OVERRIDE"]  # exactly what chown needs, nothing more
    assert argv[argv.index("--security-opt") + 1] == "no-new-privileges"
    assert argv[argv.index("--entrypoint") + 1] == ""
    assert argv[argv.index("--name") + 1].startswith("atlas-owner-reclaim-")
    tail = argv[argv.index("--entrypoint") + 3:]
    assert tail == ["/bin/chown", "-R", "1000:1000", "--", "/workspace/a", "/workspace/b"]
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin" in argv


@pytest.mark.unit
def test_reclaim_argv_refuses_relative_and_traversing_paths() -> None:
    with pytest.raises(ValueError):
        reclaim_argv("cid", "img", ["workspace/a"], 1, 1)
    with pytest.raises(ValueError):
        reclaim_argv("cid", "img", ["/workspace/../../etc"], 1, 1)
    with pytest.raises(ValueError):
        reclaim_argv("", "img", ["/workspace/a"], 1, 1)
    with pytest.raises(ValueError):
        reclaim_argv("cid", "", ["/workspace/a"], 1, 1)


@pytest.mark.unit
def test_reclaim_ownership_skips_when_docker_is_missing_not_raises() -> None:
    result = reclaim_ownership(
        ["/workspace/a"], 1000, 1000, "atlas/sandbox:latest",
        container_id="abc123", docker_exe="atlas-docker-cli-that-does-not-exist",
    )
    assert result["status"] == "skipped"
    assert "not found" in result["reason"]
    # The argv is still available for diagnostics / a later retry.
    assert result["argv"][0] == "atlas-docker-cli-that-does-not-exist"
    assert "--volumes-from" in result["argv"]


@pytest.mark.unit
def test_reclaim_ownership_requires_a_volume_source(monkeypatch) -> None:
    monkeypatch.delenv("ATLAS_DOCKER_CONTAINER", raising=False)
    with pytest.raises(ValueError):
        reclaim_ownership(["/workspace/a"], 0, 0, "img")


@pytest.mark.unit
def test_reclaim_ownership_dry_run_with_an_installed_docker() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed on this host")
    result = reclaim_ownership(
        ["/workspace/a"], 1000, 1000, "atlas/sandbox:latest",
        container_id="abc123", dry_run=True,
    )
    # On a native Windows host the platform check refuses before the dry-run plan; on
    # Linux/WSL it is a plan. Both must carry the full throwaway argv.
    assert result["status"] in {"planned", "skipped"}
    assert os.path.isabs(result["argv"][0]) or result["status"] == "skipped"
    assert result["argv"][result["argv"].index("--volumes-from") + 1] == "abc123"


@pytest.mark.unit
def test_reclaim_record_roundtrip_dedupes_and_appends(tmp_path) -> None:
    assert record_reclaim_paths(tmp_path, ["/workspace/a", "/workspace/b"]) == 2
    assert record_reclaim_paths(tmp_path, ["/workspace/b"]) == 0  # already recorded
    assert record_reclaim_paths(tmp_path, ["/workspace/b", "/workspace/c"]) == 1
    assert load_reclaim_paths(tmp_path) == ["/workspace/a", "/workspace/b", "/workspace/c"]
    raw = (tmp_path / RECLAIM_RECORD).read_bytes()
    assert raw.count(b"\0") == 3  # NUL-separated, one record per path
    clear_reclaim_paths(tmp_path)
    assert load_reclaim_paths(tmp_path) == []


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="setuid/setgid bits are POSIX-only")
def test_strip_sandbox_privileges_clears_suid_sgid_and_keeps_other_bits(tmp_path) -> None:
    root = tmp_path / "sandbox"
    root.mkdir()
    suid_file = root / "root-owned-tool"
    suid_file.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(suid_file, 0o4755)
    sgid_dir = root / "shared"
    sgid_dir.mkdir()
    os.chmod(sgid_dir, 0o2755)
    nested = sgid_dir / "nested"
    nested.write_text("x", encoding="utf-8")
    os.chmod(nested, 0o4644)
    plain = root / "plain"
    plain.write_text("x", encoding="utf-8")
    os.chmod(plain, 0o640)

    assert stat.S_IMODE(suid_file.stat().st_mode) == 0o4755
    stripped = strip_sandbox_privileges(root)
    assert stripped == 3
    assert stat.S_IMODE(suid_file.stat().st_mode) == 0o755
    assert stat.S_IMODE(sgid_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(nested.stat().st_mode) == 0o644
    assert stat.S_IMODE(plain.stat().st_mode) == 0o640
    # Dry run reports without changing anything.
    os.chmod(suid_file, 0o4711)
    assert strip_sandbox_privileges(root, dry_run=True) == 1
    assert stat.S_IMODE(suid_file.stat().st_mode) == 0o4711
    assert strip_sandbox_privileges(root) == 1
    assert stat.S_IMODE(suid_file.stat().st_mode) == 0o711


@pytest.mark.unit
@pytest.mark.skipif(os.name != "nt", reason="Windows has no setuid bits; the call is a no-op")
def test_strip_sandbox_privileges_is_a_noop_on_windows(tmp_path) -> None:
    root = tmp_path / "sandbox"
    root.mkdir()
    target = root / "file"
    target.write_text("x", encoding="utf-8")
    assert strip_sandbox_privileges(root) == 0
    assert target.read_text(encoding="utf-8") == "x"
