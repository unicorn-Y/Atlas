"""Unit tests for the DSH ``credentials-local`` port (``atlas.models.credential_store``).

Every test is hermetic: the document lives under ``tmp_path``, the environment
layers are injected, and no assertion or failure message prints a stored value —
secrets are compared through fingerprints (``fp``) and the redaction checks assert a
boolean so pytest never echoes the secret it is proving absent.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from atlas.models import credential_store as cs
from atlas.models.credential_store import (
    DOCUMENT_VERSION,
    ApiKeyRecord,
    CredentialDocumentError,
    CredentialLockTimeoutError,
    CredentialPermissionError,
    CredentialRecordEntry,
    CredentialStoreClosedError,
    CredentialStoreError,
    GrantRecord,
    LocalCredentialStore,
    assert_json_value,
    assert_owner_only,
    assert_storable_api_key,
    mask_credential,
    parse_credentials_document,
    parse_record_env,
    posix_mode_offending_bits,
    render_flat_layout_migration,
    resolve_spec,
    same_json_value,
    windows_acl_offenders,
)

#: A fake, key-shaped value; long enough that any echo would be obvious.
SECRET = "sk-test-FAKE-0123456789abcdefghijklmnop"
SECRET_ENV = "sk-env-FAKE-9876543210zyxwvutsrqponmlk"


def fp(value: str) -> str:
    """Fingerprint used in assertions so a failure never prints the value."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def assert_secret(actual: object, expected: str = SECRET) -> None:
    assert isinstance(actual, str), "expected a string credential"
    assert fp(actual) == fp(expected)


def assert_no_plaintext(secret: str, text: str) -> None:
    leaked = secret in text
    assert leaked is False, "a diagnostic echoed the stored value"


def make_store(
    tmp_path: Path, name: str = ".credentials.yaml", **kwargs: object,
) -> LocalCredentialStore:
    """A store with every environment layer pinned inside ``tmp_path``."""
    environment = kwargs.pop("environment", {})
    return LocalCredentialStore(
        tmp_path / name,
        environment=environment,  # type: ignore[arg-type]
        project_env_path=tmp_path / "absent-project.env",
        user_env_path=tmp_path / "absent-user.env",
        **kwargs,  # type: ignore[arg-type]
    )


def write_document(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".credentials.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def icacls(path: Path, *arguments: str) -> bool:
    """Run one ``icacls`` mutation; ``False`` when the environment refuses it."""
    completed = subprocess.run(
        ["icacls", str(path), *arguments],
        capture_output=True,
        text=True, encoding="utf-8",
        errors="replace",  # never inherit the host code page; invalid bytes are replaced
        check=False,
        timeout=20,
    )
    return completed.returncode == 0


# ---------------------------------------------------------------------------
# Owner-only permissions
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "offending"),
    [(0o600, 0), (0o400, 0), (0o700, 0), (0o640, 0o040), (0o644, 0o044), (0o604, 0o004)],
)
def test_posix_mode_verdict(mode: int, offending: int) -> None:
    assert posix_mode_offending_bits(mode) == offending


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_assert_owner_only_posix_rejects_group_readable(tmp_path: Path) -> None:
    path = write_document(tmp_path, f"version: 1\nrefs:\n  MY_KEY: {SECRET}\n")
    os.chmod(path, 0o600)
    assert assert_owner_only(path) is None
    os.chmod(path, 0o644)
    with pytest.raises(CredentialPermissionError) as info:
        assert_owner_only(path)
    message = str(info.value)
    assert "readable beyond its owner" in message
    assert "chmod 600" in message
    assert_no_plaintext(SECRET, message)


@pytest.mark.unit
def test_assert_owner_only_accepts_missing_file(tmp_path: Path) -> None:
    assert assert_owner_only(tmp_path / "absent.yaml") is None


@pytest.mark.unit
def test_windows_acl_verdict() -> None:
    current = "S-1-5-21-1-2-3-1001"
    entries = [
        ("S-1-5-18", 0x1F01FF),        # SYSTEM
        ("S-1-5-32-544", 0x1F01FF),    # Administrators
        ("S-1-3-4", 0x1F01FF),         # OWNER RIGHTS
        (current, 0x1F01FF),
    ]
    assert windows_acl_offenders(entries, current) == []
    assert windows_acl_offenders([("S-1-1-0", 0)], current) == []  # zero mask widens nothing
    assert windows_acl_offenders([*entries, ("S-1-1-0", 0x1200A9)], current) == ["S-1-1-0"]
    assert windows_acl_offenders([("S-1-5-11", 0x1)], current) == ["S-1-5-11"]


@pytest.mark.unit
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL check")
def test_windows_acl_over_broad_is_rejected_live(tmp_path: Path) -> None:
    path = write_document(tmp_path, f"version: 1\nrefs:\n  MY_KEY: {SECRET}\n")
    # A fresh owner-created file carries only owner-equivalent ACEs.
    assert assert_owner_only(path) is None
    if not icacls(path, "/grant", "*S-1-1-0:(R)"):
        pytest.skip("icacls could not add a test ACE in this environment")
    try:
        with pytest.raises(CredentialPermissionError) as info:
            assert_owner_only(path)
        message = str(info.value)
        assert "S-1-1-0" in message  # Everyone, named by SID (no locale dependence)
        assert "icacls" in message
        assert_no_plaintext(SECRET, message)
    finally:
        icacls(path, "/remove:g", "*S-1-1-0")


@pytest.mark.unit
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL check")
def test_read_revalidates_acl_after_external_loosening(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", SECRET)
    path = tmp_path / ".credentials.yaml"
    if not icacls(path, "/grant", "*S-1-1-0:(R)"):
        pytest.skip("icacls could not add a test ACE in this environment")
    try:
        with pytest.raises(CredentialPermissionError):
            store.resolve("MY_KEY")
    finally:
        icacls(path, "/remove:g", "*S-1-1-0")


@pytest.mark.unit
def test_permission_snapshot_exposes_no_content(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", SECRET)
    snapshot = cs.permission_snapshot(tmp_path / ".credentials.yaml")
    assert snapshot["exists"] is True
    assert_no_plaintext(SECRET, json.dumps(snapshot))


# ---------------------------------------------------------------------------
# Atomic writes
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_interrupted_write_leaves_original_intact(tmp_path: Path, monkeypatch) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", SECRET)
    path = tmp_path / ".credentials.yaml"
    before = path.read_text(encoding="utf-8")

    original_replace = cs._replace

    def fail_before_replace(source: str, destination: str) -> None:
        raise OSError(5, "simulated crash before the rename")

    monkeypatch.setattr(cs, "_replace", fail_before_replace)
    with pytest.raises(OSError):
        store.set_ref("OTHER_KEY", SECRET_ENV)
    monkeypatch.setattr(cs, "_replace", original_replace)

    after = path.read_text(encoding="utf-8")
    assert fp(after) == fp(before)  # byte-identical, compared without printing
    assert "OTHER_KEY" not in after
    leftovers = sorted(
        entry.name for entry in tmp_path.iterdir()
        if entry.name.endswith(".tmp") or ".lock" in entry.name
    )
    assert leftovers == []

    # The same store writes normally once the commit path is healthy again.
    store.set_ref("OTHER_KEY", SECRET_ENV)
    document = parse_credentials_document(path.read_text(encoding="utf-8"), str(path))
    assert set(document.refs) == {"MY_KEY", "OTHER_KEY"}


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_atomic_write_is_owner_only(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", SECRET)
    path = tmp_path / ".credentials.yaml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) & 0o077 == 0


@pytest.mark.unit
def test_committed_document_is_replaced_not_appended(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "first-value")
    first = (tmp_path / ".credentials.yaml").read_text(encoding="utf-8")
    store.set_ref("MY_KEY", "second-value")
    second = (tmp_path / ".credentials.yaml").read_text(encoding="utf-8")
    assert "first-value" not in second
    assert "second-value" in second
    assert parse_credentials_document(first, "first.yaml").refs == {"MY_KEY": "first-value"}


@pytest.mark.unit
@pytest.mark.skipif(cs.YAML is None, reason="ruamel.yaml is not installed")
def test_comment_preserving_edit(tmp_path: Path) -> None:
    path = write_document(
        tmp_path,
        "# top comment\nversion: 1\nrefs:\n  A: one\n\n# about B\n  B: two\n",
    )
    store = make_store(tmp_path)
    store.set_ref("C", "three")
    text = path.read_text(encoding="utf-8")
    assert "# top comment" in text
    assert "# about B" in text
    document = parse_credentials_document(text, str(path))
    assert document.refs == {"A": "one", "B": "two", "C": "three"}


@pytest.mark.unit
def test_rendering_falls_back_without_ruamel(tmp_path: Path, monkeypatch) -> None:
    path = write_document(tmp_path, "version: 1\nrefs:\n  A: one\n")
    monkeypatch.setattr(cs, "YAML", None)  # as on an install without ruamel.yaml
    store = make_store(tmp_path)
    store.set_ref("B", "two")
    store.modify_record("plug/r", lambda current: ApiKeyRecord(key="k-123456789012"))
    document = parse_credentials_document(path.read_text(encoding="utf-8"), str(path))
    assert document.refs == {"A": "one", "B": "two"}
    assert document.records["plug/r"] == ApiKeyRecord(key="k-123456789012")


# ---------------------------------------------------------------------------
# Serialized writes (thread lock + cross-process lock file)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_concurrent_writes_are_serialized(tmp_path: Path) -> None:
    # Two instances model two processes: their thread locks differ, so only the
    # document's cross-process lock can keep this read-modify-write serialized.
    stores = [make_store(tmp_path), make_store(tmp_path)]
    errors: list[str] = []
    count = 12

    def worker(index: int) -> None:
        try:
            stores[index % 2].set_ref(f"KEY_{index}", f"value-{index:02d}")
        except Exception as error:  # noqa: BLE001 - collected for the assertion
            errors.append(f"{type(error).__name__}: {error}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    path = tmp_path / ".credentials.yaml"
    document = parse_credentials_document(path.read_text(encoding="utf-8"), str(path))
    assert set(document.refs) == {f"KEY_{index}" for index in range(count)}
    assert all(document.refs[f"KEY_{index}"] == f"value-{index:02d}" for index in range(count))
    leftovers = [entry.name for entry in tmp_path.iterdir() if ".lock" in entry.name]
    assert leftovers == []


@pytest.mark.unit
def test_writer_lock_contention_times_out(tmp_path: Path) -> None:
    store = make_store(tmp_path, lock_wait_seconds=0.15)
    lock_path = tmp_path / ".credentials.yaml.lock"
    lock_path.write_text(f"{os.getpid()}\n", encoding="utf-8")  # a live holder: this process
    try:
        with pytest.raises(CredentialLockTimeoutError):
            store.set_ref("MY_KEY", "value")
    finally:
        lock_path.unlink()
    assert not (tmp_path / ".credentials.yaml").exists()


@pytest.mark.unit
def test_stale_lock_is_taken_over(tmp_path: Path) -> None:
    store = make_store(tmp_path, lock_wait_seconds=5.0)
    lock_path = tmp_path / ".credentials.yaml.lock"
    # Cannot-be-alive PID (max int32): the holder is proven gone and the lock is taken.
    lock_path.write_text("2147483647\n", encoding="utf-8")
    store.set_ref("MY_KEY", "value")
    assert store.resolve("MY_KEY").value == "value"
    assert not lock_path.exists()


# ---------------------------------------------------------------------------
# Reference lifecycle + resolution precedence
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unset_resolve_lifecycle(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    assert store.resolve("MY_KEY") is None
    assert store.describe("MY_KEY").configured is False
    assert store.describe("MY_KEY").writable is True

    store.set_ref("MY_KEY", SECRET)
    resolved = store.resolve("MY_KEY")
    assert resolved is not None and resolved.source == "file"
    assert_secret(resolved.value)

    info = store.describe("MY_KEY")
    assert info.configured is True and info.source == "file" and info.writable is True
    assert info.masked is not None
    assert info.masked != SECRET
    assert_no_plaintext(SECRET, info.masked)

    store.unset_ref("MY_KEY")
    assert store.resolve("MY_KEY") is None
    assert store.describe("MY_KEY").configured is False
    store.unset_ref("MY_KEY")  # removing an absent reference is a no-op


@pytest.mark.unit
@pytest.mark.parametrize("ref", ["MY_KEY", "_PRIVATE", "A1", "deepseek_api_key"])
def test_reference_names_are_validated(tmp_path: Path, ref: str) -> None:
    store = make_store(tmp_path)
    store.set_ref(ref, "value")
    assert store.resolve(ref).value == "value"


@pytest.mark.unit
@pytest.mark.parametrize("ref", ["", "1ABC", "A-B", "A.B", "A B"])
def test_invalid_reference_names_are_refused(tmp_path: Path, ref: str) -> None:
    store = make_store(tmp_path)
    with pytest.raises(TypeError):
        store.set_ref(ref, "value")
    with pytest.raises(TypeError):
        store.unset_ref(ref)
    assert not (tmp_path / ".credentials.yaml").exists()


@pytest.mark.unit
def test_empty_value_cannot_be_stored(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with pytest.raises(CredentialStoreError) as info:
        store.set_ref("MY_KEY", "")
    assert "use unset_ref" in str(info.value)
    assert not (tmp_path / ".credentials.yaml").exists()


@pytest.mark.unit
def test_resolution_precedence(tmp_path: Path) -> None:
    project = tmp_path / "project.env"
    user = tmp_path / "user.env"
    project.write_text("# project\nexport MY_KEY=project-value\n", encoding="utf-8")
    user.write_text("MY_KEY=user-value\n", encoding="utf-8")

    path = tmp_path / ".credentials.yaml"
    store = LocalCredentialStore(
        path,
        environment={"MY_KEY": "env-value"},
        project_env_path=project,
        user_env_path=user,
    )
    assert store.resolve("MY_KEY").source == "env"
    assert store.resolve("MY_KEY").value == "env-value"

    envless = LocalCredentialStore(
        path, environment={}, project_env_path=project, user_env_path=user,
    )
    resolved = envless.resolve("MY_KEY")
    assert resolved.source == "project-env" and resolved.value == "project-value"

    project.unlink()
    resolved = envless.resolve("MY_KEY")
    assert resolved.source == "user-env" and resolved.value == "user-value"

    envless.set_ref("MY_KEY", "file-value")
    resolved = envless.resolve("MY_KEY")
    assert resolved.source == "file" and resolved.value == "file-value"


@pytest.mark.unit
def test_mask_credential_never_returns_the_value() -> None:
    value = "sk-provider-" + "0123456789abcdef"
    masked = mask_credential(value)
    assert masked != value
    assert len(masked) == len(value)
    # Upstream: identifier through the first separator plus five characters, then
    # the last four, and so many masks that at least eight code points stay hidden.
    assert masked.startswith(value[: len("sk-") + 5])
    assert masked.endswith(value[-4:])
    assert mask_credential("short") == "\u2022" * 5
    assert mask_credential("") == ""
    assert mask_credential(None) == ""


# ---------------------------------------------------------------------------
# Record API
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_record_lifecycle(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    key = "my-plugin/route-1"

    assert store.read_record(key) is None
    assert store.describe_record(key).configured is False
    assert store.list_records() == []

    created = store.modify_record(
        key, lambda current: ApiKeyRecord(key=SECRET, env={"AWS_PROFILE": "default"}),
    )
    assert isinstance(created, ApiKeyRecord)
    assert_secret(created.key)

    stored = store.read_record(key)
    assert isinstance(stored, ApiKeyRecord)
    assert_secret(stored.key)
    assert stored.env == {"AWS_PROFILE": "default"}
    assert store.describe_record(key).kind == "api-key"
    assert store.describe_record(key).writable is True
    assert store.list_records() == [CredentialRecordEntry(key=key, kind="api-key")]

    updated = store.modify_record(key, lambda current: ApiKeyRecord(key=SECRET_ENV))
    assert_secret(updated.key, SECRET_ENV)
    assert store.read_record(key).env is None

    # Returning None keeps the stored record (upstream semantics).
    kept = store.modify_record(key, lambda current: None)
    assert kept is not None
    assert_secret(store.read_record(key).key, SECRET_ENV)

    store.delete_record(key)
    assert store.read_record(key) is None
    assert store.list_records() == []
    store.delete_record(key)  # deleting an absent record is a no-op


@pytest.mark.unit
def test_modify_record_sees_the_current_disk_state(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    other = make_store(tmp_path)
    key = "plug/route"
    store.modify_record(key, lambda current: GrantRecord(payload={"step": 1}))

    seen: list[object] = []

    def bump(current: GrantRecord | None) -> GrantRecord:
        seen.append(current.payload if current is not None else None)
        assert current is not None
        return GrantRecord(payload={"step": current.payload["step"] + 1})

    other.modify_record(key, bump)
    assert seen == [{"step": 1}]  # not the stale snapshot of ``other``
    assert store.read_record(key).payload == {"step": 2}


@pytest.mark.unit
def test_modify_record_validates_before_writing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    key = "plug/route"
    cases = [
        lambda current: GrantRecord(payload=float("nan")),
        lambda current: GrantRecord(payload={"nested": {1, 2}}),
        lambda current: ApiKeyRecord(key=""),
        lambda current: ApiKeyRecord(env={"BAD-NAME": "value"}),
        lambda current: ApiKeyRecord(env={"GOOD_NAME": ""}),
        lambda current: {"kind": "api-key"},
    ]
    for mutate in cases:
        with pytest.raises((CredentialDocumentError, TypeError)):
            store.modify_record(key, mutate)
    assert store.read_record(key) is None  # nothing was persisted
    assert not (tmp_path / ".credentials.yaml").exists()


@pytest.mark.unit
def test_read_record_returns_an_isolated_copy(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    key = "plug/grant"
    store.modify_record(key, lambda current: GrantRecord(payload={"tokens": [1, 2]}))
    first = store.read_record(key)
    first.payload["tokens"].append(3)
    first.payload["extra"] = True
    assert store.read_record(key).payload == {"tokens": [1, 2]}


@pytest.mark.unit
def test_record_keys_are_validated(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    for key in ("no-slash", "A/b", "a/B", "a/b/c", ""):
        with pytest.raises(TypeError):
            store.read_record(key)


@pytest.mark.unit
def test_delete_record_of_absent_key_does_not_write(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "value")
    before = (tmp_path / ".credentials.yaml").read_text(encoding="utf-8")
    assert store.delete_record("plug/absent") is None
    assert (tmp_path / ".credentials.yaml").read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Document parsing
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_empty_and_comment_only_documents_are_the_empty_store() -> None:
    for text in ("", "# only a comment\n", "---\n# nothing follows\n"):
        document = parse_credentials_document(text, "empty.yaml")
        assert document.refs == {} and document.records == {}
        assert document.ignored_keys == ()


@pytest.mark.unit
def test_document_round_trips_both_key_spaces() -> None:
    text = (
        "version: 1\n"
        "refs:\n"
        "  MY_KEY: value-one\n"
        "records:\n"
        "  plug/api: {kind: api-key, key: k-1, env: {AWS_PROFILE: default}}\n"
        "  plug/grant: {kind: grant, payload: {n: [1, 2], ok: true}}\n"
    )
    document = parse_credentials_document(text, "doc.yaml")
    assert document.refs == {"MY_KEY": "value-one"}
    assert document.records["plug/api"] == ApiKeyRecord(
        key="k-1", env={"AWS_PROFILE": "default"},
    )
    assert document.records["plug/grant"] == GrantRecord(payload={"n": [1, 2], "ok": True})
    assert same_json_value(
        document.records["plug/grant"], GrantRecord(payload={"n": [1, 2], "ok": True}),
    )
    assert document.ignored_keys == ()
    assert DOCUMENT_VERSION == 1


@pytest.mark.unit
def test_unknown_top_level_keys_are_reported_not_rejected() -> None:
    document = parse_credentials_document(
        "version: 1\nrefs:\n  MY_KEY: value\nforeign_tool: 1\n", "doc.yaml",
    )
    assert document.refs == {"MY_KEY": "value"}
    assert document.ignored_keys == ("foreign_tool",)


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "version: 1\nrefs: [1, 2]\n",
        "version: 1\nrecords: nope\n",
        "- a\n- b\n",
        "version: 2\nrefs: {}\n",
        "version: true\n",  # bool is not the integer 1
        "version: 1\nrefs:\n  MY_KEY: ''\n",
        "version: 1\nrefs:\n  MY_KEY: 42\n",
        "version: 1\nrecords:\n  plug/r: {kind: api-key, unexpected: 1}\n",
        "version: 1\nrecords:\n  plug/r: {kind: grant}\n",
        "version: 1\nrecords:\n  plug/r: {kind: mystery}\n",
        "version: 1\nrecords:\n  plug/r: {key: abc}\n",
        "version: 1\nrecords:\n  plug/r: {kind: api-key, key: ''}\n",
        "version: 1\nrecords:\n  plug/r: {kind: api-key, env: {BAD-NAME: x}}\n",
        "version: 1\nrecords:\n  plug/r: not-a-mapping\n",
    ],
)
def test_invalid_documents_are_rejected(text: str) -> None:
    with pytest.raises(CredentialDocumentError):
        parse_credentials_document(text, "bad.yaml")


@pytest.mark.unit
def test_duplicate_keys_are_rejected() -> None:
    text = "version: 1\nrefs:\n  MY_KEY: one\n  MY_KEY: two\n"
    with pytest.raises(CredentialDocumentError) as info:
        parse_credentials_document(text, "dup.yaml")
    assert "duplicate key" in str(info.value)
    assert "MY_KEY" in str(info.value)


@pytest.mark.unit
def test_invalid_yaml_error_has_position_and_no_plaintext() -> None:
    text = f'version: 1\nrefs:\n  MY_KEY: "{SECRET}\n  broken: [\n'
    with pytest.raises(CredentialDocumentError) as info:
        parse_credentials_document(text, "creds.yaml")
    message = str(info.value)
    assert "invalid document" in message
    assert "line" in message and "column" in message
    assert_no_plaintext(SECRET, message)
    # Upstream raises TypeError for shape failures; the port keeps that contract.
    assert isinstance(info.value, TypeError)


@pytest.mark.unit
def test_structure_errors_do_not_echo_values() -> None:
    secret_record_key = f'version: 1\nrecords:\n  "{SECRET}": {{kind: api-key}}\n'
    secret_version = f"version: {json.dumps(SECRET)}\nrefs: {{}}\n"
    secret_kind = (
        "version: 1\nrecords:\n  plug/r:\n"
        f"    kind: {json.dumps(SECRET)}\n"
    )
    for text in (secret_record_key, secret_version, secret_kind):
        with pytest.raises(CredentialDocumentError) as info:
            parse_credentials_document(text, "secret.yaml")
        assert_no_plaintext(SECRET, str(info.value))


@pytest.mark.unit
def test_legacy_flat_layout_gets_a_migration_hint() -> None:
    text = "# legacy\nMY_KEY: value-one\nOTHER_KEY: value-two\n"
    with pytest.raises(CredentialDocumentError) as info:
        parse_credentials_document(text, "legacy.yaml")
    message = str(info.value)
    assert "pre-release flat layout" in message
    assert "version: 1" in message
    assert "2 entries" in message
    assert "No values need to change" in message
    assert_no_plaintext("value-one", message)


@pytest.mark.unit
def test_render_flat_layout_migration_preserves_lines() -> None:
    text = "# comment\nMY_KEY: value-one\n\nOTHER_KEY: value-two\n"
    expected = (
        "version: 1\nrefs:\n  # comment\n  MY_KEY: value-one\n\n  OTHER_KEY: value-two\n"
    )
    assert render_flat_layout_migration(text) == expected
    assert render_flat_layout_migration("version: 1\nrefs:\n  A: b\n") is None
    assert render_flat_layout_migration("---\nA: b\n") is None
    assert render_flat_layout_migration("A: ''\n") is None
    assert render_flat_layout_migration("") is None
    assert render_flat_layout_migration("9BAD: value\n") is None


@pytest.mark.unit
def test_store_migrates_a_flat_document_on_boot(tmp_path: Path) -> None:
    path = write_document(tmp_path, "# legacy note\nMY_KEY: value-one\n")
    store = make_store(tmp_path)
    store.load()
    migrated = path.read_text(encoding="utf-8")
    assert migrated.startswith(f"version: {DOCUMENT_VERSION}\nrefs:\n")
    assert "# legacy note" in migrated
    resolved = store.resolve("MY_KEY")
    assert resolved is not None and resolved.source == "file" and resolved.value == "value-one"


@pytest.mark.unit
def test_store_refuses_an_invalid_document_on_boot(tmp_path: Path) -> None:
    write_document(tmp_path, "version: 2\nrefs: {}\n")
    store = make_store(tmp_path)
    with pytest.raises(CredentialDocumentError):
        store.load()


@pytest.mark.unit
def test_ignored_keys_do_not_stop_boot(tmp_path: Path) -> None:
    write_document(
        tmp_path,
        "version: 1\nrefs:\n  MY_KEY: value\nforeign_tool: {a: 1}\n",
    )
    store = make_store(tmp_path)
    resolved = store.resolve("MY_KEY")
    assert resolved is not None and resolved.value == "value"
    # A rewrite keeps the foreign entry (data-exact, not silently dropped).
    store.set_ref("OTHER_KEY", "value-two")
    document = parse_credentials_document(
        (tmp_path / ".credentials.yaml").read_text(encoding="utf-8"), "doc.yaml",
    )
    assert document.ignored_keys == ("foreign_tool",)


# ---------------------------------------------------------------------------
# JSON payload admission + storable-key admission
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_assert_json_value_accepts_nested_json() -> None:
    assert assert_json_value("payload", {"a": [1, None, True, "s", {"b": 2.5}]}) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [float("nan"), float("inf"), float("-inf"), {1, 2}, b"bytes", object()],
)
def test_assert_json_value_rejects_non_json(bad: object) -> None:
    with pytest.raises(CredentialDocumentError):
        assert_json_value("payload", bad)


@pytest.mark.unit
def test_assert_json_value_rejects_non_string_keys_and_cycles() -> None:
    with pytest.raises(CredentialDocumentError):
        assert_json_value("payload", {1: "x"})
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(CredentialDocumentError) as info:
        assert_json_value("payload", cyclic)
    assert "cyclic" in str(info.value)


@pytest.mark.unit
def test_assert_storable_api_key_rejects_unreadable_records() -> None:
    key = "plug/route"
    with pytest.raises(CredentialDocumentError) as info:
        assert_storable_api_key(key, ApiKeyRecord(key=""))
    assert "omit the field instead" in str(info.value)
    with pytest.raises(TypeError):
        assert_storable_api_key(key, ApiKeyRecord(env={"BAD-NAME": "x"}))
    with pytest.raises(CredentialDocumentError):
        assert_storable_api_key(key, ApiKeyRecord(env={"GOOD_NAME": ""}))
    assert assert_storable_api_key(key, ApiKeyRecord(key=SECRET)) is None
    assert assert_storable_api_key(key, ApiKeyRecord()) is None


@pytest.mark.unit
def test_parse_record_env_admission() -> None:
    assert parse_record_env("plug/r", None, "f.yaml") is None
    assert parse_record_env("plug/r", {"AWS_PROFILE": "default"}, "f.yaml") == {
        "AWS_PROFILE": "default",
    }
    with pytest.raises(CredentialDocumentError):
        parse_record_env("plug/r", ["AWS_PROFILE"], "f.yaml")
    with pytest.raises(CredentialDocumentError):
        parse_record_env("plug/r", {"AWS_PROFILE": ""}, "f.yaml")
    with pytest.raises(TypeError):
        parse_record_env("plug/r", {"BAD-NAME": "x"}, "f.yaml")


# ---------------------------------------------------------------------------
# Read-time reconciliation, close semantics, spec resolution
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_read_reconciles_external_edits(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "value-one")
    path = tmp_path / ".credentials.yaml"
    path.write_text(
        "version: 1\nrefs:\n  MY_KEY: value-two-longer\n", encoding="utf-8",
    )
    assert store.resolve("MY_KEY").value == "value-two-longer"

    # A mid-edit document that cannot parse keeps the last good snapshot.
    path.write_text("version: 1\nrefs: {MY_KEY: ", encoding="utf-8")
    assert store.resolve("MY_KEY").value == "value-two-longer"

    path.write_text("version: 1\nrefs:\n  MY_KEY: value-three-repaired\n", encoding="utf-8")
    assert store.resolve("MY_KEY").value == "value-three-repaired"


@pytest.mark.unit
def test_refresh_reports_changes_and_survives_bad_documents(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "value-one")
    assert store.refresh() is False
    path = tmp_path / ".credentials.yaml"
    path.write_text("version: 1\nrefs:\n  MY_KEY: value-two-longer\n", encoding="utf-8")
    assert store.refresh() is True
    assert store.resolve("MY_KEY").value == "value-two-longer"

    path.write_text("version: 1\nrefs: {broken: ", encoding="utf-8")
    assert store.refresh() is False  # warned, last good snapshot kept
    assert store.resolve("MY_KEY").value == "value-two-longer"


@pytest.mark.unit
def test_reconcile_from_disk_raises_on_an_invalid_document(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "value-one")
    (tmp_path / ".credentials.yaml").write_text("version: 9\n", encoding="utf-8")
    with pytest.raises(CredentialDocumentError):
        store.reconcile_from_disk()


@pytest.mark.unit
def test_close_refuses_writes_but_serves_reads(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", "value-one")
    store.close()
    assert store.closed is True
    with pytest.raises(CredentialStoreClosedError):
        store.set_ref("OTHER_KEY", "value-two")
    with pytest.raises(CredentialStoreClosedError):
        store.delete_record("plug/r")
    assert store.refresh() is False
    assert store.resolve("MY_KEY").value == "value-one"


@pytest.mark.unit
def test_resolve_spec_prefers_path_and_defaults_to_home(tmp_path: Path) -> None:
    home_spec = resolve_spec(home=tmp_path)
    assert home_spec.filename == str(tmp_path / ".credentials.yaml")
    explicit = tmp_path / "elsewhere.yaml"
    assert resolve_spec(explicit, home=tmp_path).filename == str(explicit)


@pytest.mark.unit
def test_store_repr_never_contains_values(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_ref("MY_KEY", SECRET)
    store.modify_record("plug/r", lambda current: GrantRecord(payload={"secret": SECRET}))
    rendered = repr(store)
    assert_no_plaintext(SECRET, rendered)
    assert "refs=1" in rendered and "records=1" in rendered


# ---------------------------------------------------------------------------
# Integration: AtlasCredentialPool delegating secret I/O to the local store
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_pool_reads_secrets_from_the_local_store(tmp_path: Path, monkeypatch) -> None:
    from atlas import config
    from atlas.models.credentials import AtlasCredentialPool, LocalCredentialRecordStore

    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    config.save_user_settings({
        "custom_models": [{"id": "keep-me"}],
        "providers": {
            "deepseek": {
                "keys": [
                    {"id": "k1", "label": "one"},
                    {"id": "k2", "label": "two"},
                ],
            },
        },
    })

    store = make_store(tmp_path)
    adapter = LocalCredentialRecordStore(store)
    account_one = "atlas.provider.deepseek.key.k1"
    account_two = "atlas.provider.deepseek.key.k2"
    adapter.set(account_one, SECRET)
    adapter.set(account_two, SECRET_ENV)

    pool = AtlasCredentialPool("deepseek", local_store=store)
    assert pool.has_credentials() is True
    assert pool.has_available() is True
    first = pool.select()
    assert first is not None and first.id == "k1"
    assert_secret(first.runtime_api_key)

    rotated = pool.mark_exhausted_and_rotate(
        status_code=429, api_key_hint=first.runtime_api_key, credential_id=first.id,
    )
    assert rotated is not None and rotated.id == "k2"
    assert_secret(rotated.runtime_api_key, SECRET_ENV)

    settings_text = (tmp_path / "user-settings.json").read_text(encoding="utf-8")
    assert "keep-me" in settings_text
    assert_no_plaintext(SECRET, settings_text)
    assert_no_plaintext(SECRET_ENV, settings_text)


@pytest.mark.unit
def test_local_record_store_maps_accounts_to_valid_record_keys(tmp_path: Path) -> None:
    from atlas.models.credential_grammar import parse_credential_key
    from atlas.models.credentials import LocalCredentialRecordStore

    store = make_store(tmp_path)
    adapter = LocalCredentialRecordStore(store)
    account = "atlas.provider.deepseek.key.550e8400-e29b-41d4-a716-446655440000"
    record_key = LocalCredentialRecordStore.record_key(account)
    assert parse_credential_key(record_key) == record_key  # grammar-valid address

    assert adapter.get(account) is None
    adapter.set(account, SECRET)
    assert_secret(adapter.get(account))
    adapter.delete(account)
    assert adapter.get(account) is None
    with pytest.raises(ValueError):
        adapter.set(account, "")


@pytest.mark.unit
def test_pool_prefers_an_explicitly_injected_store(tmp_path: Path) -> None:
    from atlas.models.credentials import AtlasCredentialPool

    class FakeSecretStore:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def get(self, account: str) -> str | None:
            return self.values.get(account)

        def set(self, account: str, value: str) -> None:
            self.values[account] = value

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

    fake = FakeSecretStore()
    local = make_store(tmp_path)
    pool = AtlasCredentialPool("deepseek", store=fake, local_store=local)
    assert pool._store is fake  # explicit store wins, as documented


@pytest.mark.unit
def test_models_package_imports_still_work() -> None:
    import atlas.models  # noqa: F401 - the package __init__ must stay importable
    from atlas.models import credential_grammar, credential_store, credentials  # noqa: F401
