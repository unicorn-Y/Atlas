"""HPACK-50 多 Profile 隔离、名字校验与脱敏导出。"""

from __future__ import annotations

import json

import pytest

from atlas.profiles.export import (
    export_profile_bundle,
    import_profile_bundle,
    write_profile_bundle,
)
from atlas.profiles.store import (
    ProfileExistsError,
    ProfileNotFoundError,
    ProfileStore,
)
from atlas.sessions.portability_io._redaction import SecretLiteralError, assert_no_secret_literals

pytestmark = pytest.mark.unit

_SECRET = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF"
_SECRET2 = "sk-abcdefghijklmnopqrstuvwxyz012345"


def test_profiles_are_isolated_and_active_pointer_switches(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    alpha = store.create(
        "alpha",
        description="甲",
        provider="openai",
        model="m1",
        model_config={"temperature": 0, "name": "m1"},
    )
    beta = store.create("beta", model="m2")
    assert alpha.model_config == {"temperature": 0, "name": "m1"}
    assert store.get("alpha").model_config == {"temperature": 0, "name": "m1"}
    assert store.paths("alpha").state_db == alpha.state_db
    assert alpha.home == alpha.paths.home
    assert alpha.paths.home != beta.paths.home
    assert alpha.paths.state_db != beta.paths.state_db
    assert alpha.paths.memory_db != beta.paths.memory_db
    assert alpha.paths.state_db == alpha.paths.home / "state.db"
    assert beta.paths.memory_db == beta.paths.home / "data" / "atlas.db"
    assert alpha.paths.home.parent.name == "alpha"
    assert alpha.paths.home.parent.parent == store.root
    for record in (alpha, beta):
        assert record.paths.home.is_dir()
        assert (record.paths.home / "data").is_dir()
        assert (record.paths.home / "config").is_dir()
    # 两个 Profile 不共享任何文件路径
    alpha_file = alpha.paths.home / "data" / "note.md"
    alpha_file.write_text("alpha only", encoding="utf-8")
    assert not (beta.paths.home / "data" / "note.md").exists()
    assert [record.name for record in store.list()] == ["alpha", "beta"]

    assert store.get_active() is None
    assert store.set_active("alpha") == "alpha"
    assert store.get_active() == "alpha"
    store.set_active("beta")
    assert store.get_active() == "beta"

    trash = store.delete("alpha")
    assert not alpha.paths.profile_dir.exists()
    assert trash.exists() and trash.parent.name == ".deleted"
    assert [record.name for record in store.list()] == ["beta"]
    assert store.get_active() == "beta"
    store.delete("beta")
    assert store.get_active() is None
    assert [record.name for record in store.list()] == []
    with pytest.raises(ProfileNotFoundError):
        store.get("alpha")
    other_store = ProfileStore(tmp_path / "profiles-2")
    other_store.create("beta")
    with pytest.raises(ProfileExistsError):
        other_store.create("beta")


@pytest.mark.parametrize(
    "name",
    ["../evil", "a/b", "..", "/abs", "default", "CON", "-x", "", "  ", "a" * 65],
)
def test_profile_names_reject_traversal_and_reserved(tmp_path, name):
    store = ProfileStore(tmp_path / "profiles")
    with pytest.raises(ValueError):
        store.create(name)
    assert not (tmp_path / "evil").exists()
    assert store.list() == []


def test_profile_export_scrubs_secrets_and_excludes_credentials(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    record = store.create("beta", description="导出测试", model="m2")
    config = record.paths.config_path
    config.write_text(
        'model = "m2"\n'
        f'openai_key = "{_SECRET}"\n'
        'api_key = "${OPENAI_API_KEY}"\n',
        encoding="utf-8",
    )
    memory = record.paths.home / "data" / "MEMORY.md"
    memory.write_text(f"记住：{_SECRET2}\n", encoding="utf-8")
    secret_json = record.paths.home / "data" / "settings.json"
    secret_json.write_text(json.dumps({"password": "hunter2", "model": "m2"}), encoding="utf-8")
    database = record.paths.home / "data" / "atlas.db"
    database.write_bytes(b"SQLite format 3\x00" + b"\0" * 64)
    vault = record.paths.home / "data" / "vault"
    vault.mkdir()
    (vault / "secret.json").write_text('{"token": "vault-token"}', encoding="utf-8")
    env_file = record.paths.home / "config" / ".env"
    env_file.write_text(f"OPENAI_API_KEY={_SECRET2}", encoding="utf-8")

    bundle = export_profile_bundle("beta", store=store)
    serialized = json.dumps(bundle, ensure_ascii=False)
    assert bundle["format"] == "atlas.profile.bundle.v1"
    assert _SECRET not in serialized
    assert _SECRET2 not in serialized
    assert "${OPENAI_API_KEY}" in serialized
    assert "hunter2" not in serialized
    assert "vault-token" not in serialized
    reasons = {item["path"]: item["reason"] for item in bundle["manifest"]["excluded"]}
    assert reasons["data/vault/secret.json"] == "credentials"
    assert reasons["config/.env"] == "credentials"
    assert "data/atlas.db" not in reasons
    assert bundle["manifest"]["metadata_only_count"] == 1
    assert bundle["manifest"]["redacted_fields"] > 0
    assert bundle["manifest"]["secret_literals"] == 0
    database_entry = next(item for item in bundle["files"] if item["path"] == "data/atlas.db")
    assert database_entry["included"] is False
    assert database_entry["reason"] == "database"
    assert len(database_entry["sha256"]) == 64
    included = {item["path"]: item for item in bundle["files"] if item.get("included")}
    assert "content" in included["config/atlas.toml"]
    assert _SECRET not in included["config/atlas.toml"]["content"]

    with pytest.raises(SecretLiteralError, match="密钥字面量"):
        assert_no_secret_literals({"leak": _SECRET}, origin="测试导出")
    with pytest.raises(SecretLiteralError):
        write_profile_bundle({"files": [{"content": _SECRET}]}, tmp_path / "leak.json")
    assert not (tmp_path / "leak.json").exists()

    output = tmp_path / "bundle.json"
    assert write_profile_bundle(bundle, output) == output
    with pytest.raises(FileExistsError):
        write_profile_bundle(bundle, output)
    write_profile_bundle(bundle, output, overwrite=True)
    assert json.loads(output.read_text(encoding="utf-8"))["profile"]["name"] == "beta"

    imported_store = ProfileStore(tmp_path / "profiles-import")
    imported = import_profile_bundle(bundle, store=imported_store)
    assert imported.name == "beta"
    imported_config = imported.paths.config_path.read_text(encoding="utf-8")
    assert _SECRET not in imported_config
    assert "${OPENAI_API_KEY}" in imported_config
    assert not (imported.paths.home / "data" / "vault" / "secret.json").exists()
    with pytest.raises(ProfileExistsError, match="不会静默覆盖"):
        import_profile_bundle(bundle, store=imported_store)
    assert import_profile_bundle(bundle, store=imported_store, overwrite=True).name == "beta"
    with pytest.raises(ValueError, match="格式不受支持"):
        import_profile_bundle({"format": "unknown"}, store=imported_store)
    evil_bundle = {
        "format": "atlas.profile.bundle.v1",
        "profile": {"name": "gamma"},
        "files": [{"path": "../escape.txt", "included": True, "content": "x"}],
    }
    with pytest.raises(ValueError, match="路径不安全"):
        import_profile_bundle(evil_bundle, store=imported_store)
    assert not (tmp_path / "escape.txt").exists()
