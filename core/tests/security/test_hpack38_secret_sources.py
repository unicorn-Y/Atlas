"""HPACK-38: external secret sources, vault backends, and login-prompt classification.

The built-ins are exercised against real temp files / fake environment mappings.
The keyring backends are probed with the dependency deliberately missing, which is
the required no-hard-dependency behaviour. No mock library internals are patched.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from atlas.security.redaction import (
    StreamEgressRedactor,
    clear_secret_source_values,
    clear_vault_redaction_values,
    redact_for_egress,
)
from atlas.security.secret_sources import (
    CUSTOM_VAULT_BACKENDS,
    CustomSecretSource,
    CustomVaultBackendRegistry,
    EnvSecretSource,
    EnvVaultBackend,
    FileSecretSource,
    FileVaultBackend,
    KeychainVaultBackend,
    KeyringSecretSource,
    VaultBackendReadOnly,
    VaultCorruptedError,
    classify_vault_login_request,
    clear_secret_sources,
    describe_secret_sources,
    get_secret,
    is_login_or_password_prompt,
    load_secret_sources_from_config,
    register_secret_source,
    resolve_vault_secret,
)
import atlas.security.secret_sources.vault_backends as vault_backends

pytestmark = pytest.mark.unit

SECRET = "opaque-source-value-9f3a2b"


@pytest.fixture(autouse=True)
def _clean_state():
    clear_secret_sources()
    clear_secret_source_values()
    clear_vault_redaction_values()
    CUSTOM_VAULT_BACKENDS.clear()
    yield
    clear_secret_sources()
    clear_secret_source_values()
    clear_vault_redaction_values()
    CUSTOM_VAULT_BACKENDS.clear()


# --- secret sources ----------------------------------------------------------
def test_env_secret_source_reads_prefixed_names_and_registers_the_value():
    source = EnvSecretSource(prefix="ATLAS_TEST_SECRET_", environ={
        "ATLAS_TEST_SECRET_DB_URL": SECRET,
        "ATLAS_TEST_SECRET_SHORT": "abc",  # too short to register, still returned
        "PATH": "/usr/bin",
    })
    assert source.names() == ["DB_URL", "SHORT"]
    assert source.get("DB_URL") == SECRET
    assert source.get("SHORT") == "abc"
    assert source.get("MISSING") is None
    meta = source.describe()
    assert meta["kind"] == "env" and meta["prefix"] == "ATLAS_TEST_SECRET_"
    assert SECRET not in str(meta)
    assert SECRET not in redact_for_egress(f"sees {SECRET}")


def test_file_secret_source_json_and_dotenv(tmp_path):
    json_path = tmp_path / "secrets.json"
    json_path.write_text(json.dumps({"DB_PASSWORD": SECRET, "REGION": "eu"}), encoding="utf-8")
    source = FileSecretSource(json_path, format="json")
    assert source.available() is True
    assert source.names() == ["DB_PASSWORD", "REGION"]
    assert source.get("DB_PASSWORD") == SECRET
    assert SECRET not in str(source.describe())
    assert SECRET not in redact_for_egress(f"x {SECRET} y")

    dotenv_path = tmp_path / "secrets.env"
    dotenv_path.write_text(
        f'# comment\nexport DB_PASSWORD="{SECRET}"\nAPI_TOKEN=plain-token-9f3a2b\n',
        encoding="utf-8",
    )
    dotenv = FileSecretSource(dotenv_path, format="dotenv")
    assert dotenv.get("DB_PASSWORD") == SECRET
    assert dotenv.get("API_TOKEN") == "plain-token-9f3a2b"
    assert dotenv.get("MISSING") is None
    assert dotenv.describe()["format"] == "dotenv"


def test_keyring_secret_source_is_optional_and_never_hard_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)  # import keyring -> ImportError
    source = KeyringSecretSource(service="atlas-test")
    assert source.available() is False
    assert source.get("anything") is None
    assert source.names() == []
    assert source.describe()["available"] is False


def test_custom_secret_source_registry_and_get_secret():
    source = CustomSecretSource("custom-test", values={"DB_URL": SECRET})
    assert register_secret_source(source, name="custom-test") is True
    assert register_secret_source(source, name="custom-test") is False  # duplicate refused
    assert get_secret("DB_URL") == SECRET
    assert get_secret("MISSING", default="fallback") == "fallback"
    assert SECRET not in redact_for_egress(SECRET)
    assert [meta["name"] for meta in describe_secret_sources()] == ["custom-test"]


def test_load_secret_sources_from_config_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.delenv("ATLAS_SECRET_SOURCES", raising=False)
    assert load_secret_sources_from_config({}) == []

    dotenv_path = tmp_path / "source.env"
    dotenv_path.write_text(f"DB_PASSWORD={SECRET}\n", encoding="utf-8")
    config = {
        "security": {
            "secret_sources": [
                {"type": "env", "prefix": "ATLAS_TEST_SECRET_", "name": "test-env"},
                {"type": "file", "path": str(dotenv_path), "format": "dotenv", "name": "test-file"},
                {"type": "bogus"},
            ]
        }
    }
    monkeypatch.setenv("ATLAS_TEST_SECRET_DB_URL", SECRET)
    added = load_secret_sources_from_config(config)
    assert added == ["test-env", "test-file"]
    assert get_secret("DB_PASSWORD") == SECRET
    assert SECRET not in redact_for_egress(f"x {SECRET}")


# --- vault backends ----------------------------------------------------------
def test_env_vault_backend_roundtrip_and_registration():
    environ: dict[str, str] = {}
    backend = EnvVaultBackend(prefix="ATLAS_VAULT_", environ=environ)
    backend.set("DB_PASSWORD", SECRET)
    assert backend.get("DB_PASSWORD") == SECRET
    assert backend.list_names() == ["DB_PASSWORD"]
    assert SECRET not in redact_for_egress(SECRET)
    assert backend.delete("DB_PASSWORD") is True
    assert backend.delete("DB_PASSWORD") is False
    assert backend.get("DB_PASSWORD") is None


def test_file_vault_backend_atomic_write_and_permissions(tmp_path, monkeypatch):
    path = tmp_path / "vault" / "secrets.json"
    backend = FileVaultBackend(path)

    replace_calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        replace_calls.append((str(src), str(dst)))
        real_replace(src, dst)

    secured: list[Path] = []
    real_secure = vault_backends._secure_file

    def tracking_secure(target, mode):
        secured.append(Path(target))
        real_secure(target, mode)

    monkeypatch.setattr(vault_backends.os, "replace", tracking_replace)
    monkeypatch.setattr(vault_backends, "_secure_file", tracking_secure)

    backend.set("FIRST", SECRET)
    backend.set("SECOND", "opaque-second-value-9f3a")

    assert len(replace_calls) == 2
    for src, dst in replace_calls:
        assert src.endswith(".tmp")
        assert Path(dst) == path
    assert not list(path.parent.glob("*.tmp"))
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "FIRST": SECRET, "SECOND": "opaque-second-value-9f3a",
    }
    assert path in secured
    if os.name != "nt":
        assert (path.stat().st_mode & 0o077) == 0  # 0600: no group/other access

    assert backend.get("FIRST") == SECRET
    assert backend.list_names() == ["FIRST", "SECOND"]
    assert backend.delete("FIRST") is True
    assert backend.list_names() == ["SECOND"]
    assert SECRET not in redact_for_egress(SECRET)


def test_corrupt_file_vault_preserves_original_and_creates_private_backup(tmp_path):
    path = tmp_path / "vault.json"
    original = b'{"broken":'
    path.write_bytes(original)
    backend = FileVaultBackend(path)

    with pytest.raises(VaultCorruptedError):
        backend.set("NEXT", "value")

    assert path.read_bytes() == original
    backups = list(tmp_path.glob("vault.json.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original
    if os.name != "nt":
        assert backups[0].stat().st_mode & 0o777 == 0o600


def test_keychain_vault_backend_is_optional(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    backend = KeychainVaultBackend(service="atlas-test")
    assert backend.available() is False
    assert backend.get("anything") is None
    assert backend.list_names() == []
    with pytest.raises(VaultBackendReadOnly):
        backend.set("anything", "value")


class _MemoryVault:
    def __init__(self):
        self.values: dict[str, str] = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        self.values[name] = value

    def delete(self, name):
        return self.values.pop(name, None) is not None

    def list_names(self):
        return sorted(self.values)


def test_custom_vault_backend_registry():
    registry = CustomVaultBackendRegistry()
    backend = _MemoryVault()
    assert registry.register("memory", backend) is True
    assert registry.register("memory", backend) is False
    assert registry.get_backend("memory") is backend
    assert registry.list_names() == ["memory"]

    backend.set("DB_PASSWORD", SECRET)
    assert resolve_vault_secret(backend, "DB_PASSWORD") == SECRET
    assert SECRET not in redact_for_egress(SECRET)
    assert registry.unregister("memory") is True
    assert registry.get_backend("memory") is None


def test_vault_value_flows_into_streaming_flush(tmp_path):
    path = tmp_path / "vault.json"
    backend = FileVaultBackend(path)
    backend.set("DB_PASSWORD", SECRET)

    redactor = StreamEgressRedactor()
    emitted = ""
    for ch in f"the value is {SECRET} and then":
        emitted = redactor.feed(ch)
        assert SECRET not in emitted
    tail = redactor.flush()
    assert SECRET not in emitted + tail
    assert "the value is" in emitted + tail


# --- login prompt classifier -------------------------------------------------
def test_login_prompt_classifier_positive_and_negative():
    assert is_login_or_password_prompt("Please enter your password") is True
    assert is_login_or_password_prompt("Type the vault master password to continue") is True
    assert is_login_or_password_prompt("请输入密码后继续") is True
    assert is_login_or_password_prompt("The password was rejected; try /reset") is False
    assert is_login_or_password_prompt("What is the capital of France?") is False
    assert is_login_or_password_prompt("") is False
    assert is_login_or_password_prompt(None) is False

    verdict = classify_vault_login_request("Please enter your password")
    assert verdict["kind"] == "password_prompt"
    assert verdict["send_secret_in_chat"] is False
    assert verdict["channel_guidance"]

    local = classify_vault_login_request("Open Atlas and unlock the vault on this machine")
    assert local["kind"] == "local_login_hint"
    assert local["send_secret_in_chat"] is False

    none = classify_vault_login_request("Nothing sensitive here")
    assert none == {"kind": "none", "send_secret_in_chat": False, "channel_guidance": ""}
    # The classifier output never echoes the input text.
    assert "hunter2" not in str(classify_vault_login_request("Please enter your password hunter2"))
