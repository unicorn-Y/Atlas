"""HPACK-54 remote sandbox mount registry: whitelist, containment, symlink safety."""

from __future__ import annotations

import contextvars
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture()
def atlas_home(tmp_path, monkeypatch):
    from atlas.engine.atlas_constants import reset_atlas_home_override, set_atlas_home_override
    from atlas.engine.tools import credential_files as cf

    home = tmp_path / "home"
    home.mkdir()
    token = set_atlas_home_override(home)

    import atlas.skills as skills_package

    monkeypatch.setattr(skills_package, "SKILLS_DIR", tmp_path / "no-bundled-skills", raising=False)
    import atlas.library.runtime as library_runtime

    monkeypatch.setattr(library_runtime, "library_skills_dir", lambda: tmp_path / "no-library-skills")

    cf.clear_credential_files()
    cf._safe_skills_tempdir = None
    try:
        yield home
    finally:
        cf.clear_credential_files()
        cf._safe_skills_tempdir = None
        reset_atlas_home_override(token)


def _skill_file(home: Path, relative: str, content: str = "{}") -> Path:
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_directory_link(link: Path, target: Path) -> None:
    """Create a symlink, or an unprivileged Windows directory junction when symlinks fail."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        import subprocess

        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode == 0:
            return
        raise OSError(result.stderr.strip() or "mklink /J failed")
    raise OSError("directory links unavailable on this host")


def test_skill_service_token_registers_and_mounts(atlas_home):
    from atlas.engine.tools import credential_files as cf

    _skill_file(atlas_home, "skills/demo/token.json")

    assert cf.register_credential_file("skill:demo/token.json") is True
    assert cf.register_credential_file("skills/demo/token.json") is True
    mounts = cf.get_credential_file_mounts()
    entry = next(m for m in mounts if m["container_path"].endswith("skills/demo/token.json"))
    assert entry["container_path"] == "/root/.hermes/skills/demo/token.json"
    assert entry["host_path"] == str((atlas_home / "skills/demo/token.json").resolve())

    transient = cf.get_credential_file_mounts(["skill:demo/token.json"])
    assert transient and isinstance(transient[0], cf.Mount)


def test_master_secrets_never_mount(atlas_home):
    from atlas.engine.tools import credential_files as cf

    secrets = (
        ".env", "auth.json", "mcp-tokens/main.json", ".netrc", "id_rsa",
        "credentials.json", "service.pem", "server.key", "config.toml",
    )
    for name in secrets:
        _skill_file(atlas_home, f"skills/demo/{name}", "secret")
        assert cf.register_credential_file(f"skill:demo/{name}") is False, name
        assert cf.register_credential_file(name) is False, name

    assert cf.get_credential_file_mounts() == []


def test_containment_rejects_absolute_and_traversal(atlas_home, tmp_path):
    from atlas.engine.tools import credential_files as cf

    _skill_file(atlas_home, "skills/demo/token.json")
    _skill_file(atlas_home, "outside.txt")
    (tmp_path / "outside-secret.json").write_text("{}", encoding="utf-8")

    assert cf._contained_host_path(atlas_home, "outside.txt") is not None
    assert cf._contained_host_path(atlas_home, str(atlas_home / "outside.txt")) is None
    assert cf._contained_host_path(atlas_home, "../outside-secret.json") is None
    assert cf.register_credential_file("../outside-secret.json") is False
    assert cf.register_credential_file("skill:../../outside-secret.json") is False
    assert cf.register_credential_file("C:\\Windows\\System32\\drivers\\etc\\hosts") is False


def test_symlink_escape_is_rejected(atlas_home, tmp_path):
    from atlas.engine.tools import credential_files as cf

    outside = tmp_path / "outside-secret-dir"
    outside.mkdir()
    (outside / "secret.json").write_text("top secret", encoding="utf-8")
    link = atlas_home / "skills" / "demo" / "leakdir"
    try:
        _make_directory_link(link, outside)
    except OSError as exc:
        pytest.skip(f"directory links unavailable on this host: {exc}")

    assert cf._contained_host_path(atlas_home, "skills/demo/leakdir/secret.json") is None
    assert cf.register_credential_file("skill:demo/leakdir/secret.json") is False


def test_skills_directory_gets_symlink_free_copy(atlas_home, tmp_path):
    from atlas.engine.tools import credential_files as cf

    _skill_file(atlas_home, "skills/demo/SKILL.md", "# demo")
    _skill_file(atlas_home, "skills/demo/token.json")
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    link = atlas_home / "skills" / "demo" / "leakdir"
    try:
        _make_directory_link(link, outside)
    except OSError as exc:
        pytest.skip(f"directory links unavailable on this host: {exc}")

    mounts = cf.get_skills_directory_mount()
    home_mount = next(m for m in mounts if m["container_path"] == "/root/.hermes/skills")
    copied = Path(home_mount["host_path"])
    assert copied != atlas_home / "skills"
    assert (copied / "demo" / "SKILL.md").is_file()
    assert not (copied / "demo" / "leakdir").exists()
    assert not (copied / "demo" / "leakdir" / "secret.txt").exists()
    assert not any(cf._is_link_like(path) for path in copied.rglob("*"))

    files = cf.iter_skills_files()
    assert any(m["container_path"].endswith("/demo/token.json") for m in files)
    assert not any("leakdir" in m["container_path"] for m in files)


def test_cache_mounts_files_and_agent_visible_paths(atlas_home, monkeypatch):
    from atlas.engine.tools import credential_files as cf

    mounts = cf.get_cache_directory_mounts()
    assert any(m["container_path"] == "/root/.hermes/cache/images" for m in mounts)
    image = atlas_home / "cache" / "images" / "shot.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"\x89PNG\r\n\x1a\n")

    files = cf.iter_cache_files()
    assert any(Path(m["host_path"]) == image for m in files)

    monkeypatch.setenv("TERMINAL_ENV", "docker")
    assert cf.to_agent_visible_cache_path(str(image)) == "/root/.hermes/cache/images/shot.png"

    monkeypatch.setenv("TERMINAL_ENV", "local")
    assert cf.to_agent_visible_cache_path(str(image)) == str(image)


def test_contextvar_registry_isolates_sessions(atlas_home):
    from atlas.engine.tools import credential_files as cf

    _skill_file(atlas_home, "skills/demo/token.json")
    assert cf.register_credential_file("skill:demo/token.json") is True
    assert cf.get_credential_file_mounts()

    fresh_context = contextvars.Context()
    other_mounts = fresh_context.run(cf.get_credential_file_mounts)
    assert not any("skills/demo/token.json" in m["container_path"] for m in other_mounts)
    # The original context still sees its registration.
    assert any("skills/demo/token.json" in m["container_path"]
               for m in cf.get_credential_file_mounts())

    cf.clear_credential_files()
    assert cf.get_credential_file_mounts() == []