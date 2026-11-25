"""HPACK-53: snapshot secrets travel over an inherited fd, never onto disk."""

import os
import shlex
import shutil
import subprocess

import pytest

from atlas.engine.tools.environments.base_session_env import (
    _export_dump_excluding_session_vars,
    _secret_handoff_snippet,
    _secret_restore_lines,
    _snapshot_bootstrap_script,
    _wrap_command_script,
)
from atlas.engine.tools.environments.secret_handoff import (
    GENERATION_PREFIX,
    SecretHandoffError,
    SecretHandoffRegistry,
    UnknownSecretTokenError,
    new_generation,
    parse_handoff_records,
    read_generation,
)


def _bash() -> str:
    found = shutil.which("bash")
    if not found:
        pytest.skip("bash is required for the snapshot handoff probe")
    return found


@pytest.mark.unit
def test_registry_publish_and_restore_roundtrip() -> None:
    registry = SecretHandoffRegistry()
    generation = new_generation()
    payload = b'ATLAS_TOKEN=declare -x ATLAS_TOKEN="s3cret"\0\0'
    assert registry.publish(payload, token=generation) == generation
    assert registry.restore(generation) == b'declare -x ATLAS_TOKEN="s3cret"\n'
    assert "ATLAS_TOKEN" in registry.names()
    assert len(registry) == 1


@pytest.mark.unit
def test_registry_rejects_unknown_invalid_and_unclosed_generations() -> None:
    registry = SecretHandoffRegistry()
    with pytest.raises(UnknownSecretTokenError):
        registry.restore("deadbeef")
    with pytest.raises(UnknownSecretTokenError):
        registry.restore("not a token; rm -rf /")
    with pytest.raises(SecretHandoffError):
        registry.publish(b'ATLAS_TOKEN=declare -x ATLAS_TOKEN="cut"')  # never closed
    with pytest.raises(SecretHandoffError):
        registry.publish(b"")  # no dump at all
    assert len(registry) == 0  # a failed dump keeps nothing


@pytest.mark.unit
def test_registry_enforces_size_and_pending_caps() -> None:
    tiny = SecretHandoffRegistry(max_bytes=16)
    with pytest.raises(SecretHandoffError):
        tiny.publish(b"A=declare -x A=" + b"x" * 32 + b"\0\0")

    bounded = SecretHandoffRegistry(pending_kept=2)
    tokens = [bounded.publish(f"A{i}=declare -x A{i}=\"v\"\0\0".encode()) for i in range(3)]
    with pytest.raises(UnknownSecretTokenError):
        bounded.restore(tokens[0])  # evicted oldest, never returns a foreign dump
    assert bounded.restore(tokens[2]) == b'declare -x A2="v"\n'


@pytest.mark.unit
def test_parse_records_ignores_malformed_names_and_handles_empty_set() -> None:
    assert parse_handoff_records(b"\0") == {}
    assert parse_handoff_records(b"\0\0") == {}
    parsed = parse_handoff_records(b'GOOD=declare -x GOOD="1"\0bad-name=x\0\0')
    assert parsed == {"GOOD": 'declare -x GOOD="1"'}


@pytest.mark.unit
def test_read_generation_handles_crlf_missing_and_invalid_files(tmp_path) -> None:
    generation = new_generation()
    crlf = tmp_path / "snapshot-crlf.sh"
    crlf.write_bytes(f"__sgen={generation}\r\nexport A=1\r\n".encode())
    assert read_generation(crlf) == generation
    lf = tmp_path / "snapshot-lf.sh"
    lf.write_bytes(f"__sgen={generation}\nexport A=1\n".encode())
    assert read_generation(lf) == generation
    assert read_generation(tmp_path / "missing.sh") == ""
    invalid = tmp_path / "snapshot-invalid.sh"
    invalid.write_bytes(b"__sgen=bad gen; rm -rf /\n")
    assert read_generation(invalid) == ""


@pytest.mark.unit
def test_handoff_snippet_and_restore_reject_shell_injection() -> None:
    with pytest.raises(ValueError):
        _secret_handoff_snippet("3; touch /tmp/pwned", ("A",), "abc")
    with pytest.raises(ValueError):
        _secret_handoff_snippet("3", ("A",), "abc; touch /tmp/pwned")
    with pytest.raises(ValueError):
        _secret_restore_lines("$(touch /tmp/pwned)")
    # Valid shapes render the marker line and both fd directions.
    snippet = _secret_handoff_snippet("3", ("MY_CRED",), "gen123")
    assert "__sgen=%s\\n" in snippet and ">&3" in snippet and "MY_CRED" in snippet
    restore = _secret_restore_lines("7")
    assert "<&7" in restore and "__sgen" in restore


@pytest.mark.unit
def test_builders_accept_per_spawn_fd_placeholders_for_late_substitution() -> None:
    """The backend spawns first and substitutes the fd number afterwards.

    Placeholders are a fixed-character-set shape (never arbitrary text), so this stays
    injection-safe while allowing the launch side to fill in real descriptors.
    """
    session = "0123456789ab"
    sfd = f"__ATLAS_SFD_{session}__"
    sgen = f"__ATLAS_SGEN_{session}__"
    ssrc = f"__ATLAS_SSRC_{session}__"
    srst = f"__ATLAS_SRST_{session}__"
    snippet = _secret_handoff_snippet(sfd, ("MY_CRED",), sgen)
    assert f">&{sfd}" in snippet and f"__sgen=%s\\n' {sgen}" in snippet
    script = _wrap_command_script(
        "echo hi", quoted_cwd="/tmp", quoted_snap="/tmp/snap",
        snap_tmp_template="/tmp/snap.tmp.XXXXXXXXXX", passthrough_names=(),
        snapshot_ready=True, cwd_marker="__MARK__",
        secret_fd=sfd, secret_names=(), secret_gen=sgen,
        secret_src=ssrc, secret_restore=srst,
    )
    assert f"source /dev/fd/{ssrc}" in script
    assert f"eval 'echo hi' {sfd}>&- {ssrc}>&- {srst}<&-" in script
    # Arbitrary text is still refused: only digits or this placeholder shape pass.
    with pytest.raises(ValueError):
        _secret_restore_lines("__ATLAS_SRST_zzzz__")
    with pytest.raises(ValueError):
        _secret_handoff_snippet("__ATLAS_SFD_0123456789ab__x", (), "gen")


@pytest.mark.unit
def test_snapshot_file_carries_only_generation_and_restore_recovers_secret(tmp_path) -> None:
    """Real bash, real fd, real files: the snapshot on disk must not hold the secret.

    A one-shot shell script exports a secret, opens a real file as fd 3, runs the exact
    dump snippet the environment uses, then closes the fd. The dump's stdout becomes the
    snapshot file; the declarations arrive on fd 3. No mocks: the source of truth is the
    bytes of both files.
    """
    bash = _bash()
    generation = new_generation()
    snapshot = tmp_path / "snapshot.sh"
    channel = tmp_path / "channel.bin"
    secret = "sk-live-supersecret-value-42"
    snippet = _export_dump_excluding_session_vars(
        '"$snap_path"', (), secret_fd="3", secret_names=("ATLAS_API_KEY",), secret_gen=generation,
    )
    script = "\n".join([
        "umask 077",
        f"snap_path={shlex.quote(str(snapshot))}",
        f"exec 3>{shlex.quote(str(channel))}",
        snippet,
        "exec 3>&-",
    ])
    env = {**os.environ, "ATLAS_API_KEY": secret, "ATLAS_PLAIN": "visible-value"}
    completed = subprocess.run(
        [bash, "-c", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, timeout=15)
    assert completed.returncode == 0, completed.stderr

    snapshot_bytes = snapshot.read_bytes()
    assert snapshot_bytes.split(b"\n", 1)[0] == f"{GENERATION_PREFIX}{generation}".encode()
    assert secret.encode() not in snapshot_bytes
    assert b"ATLAS_API_KEY" not in snapshot_bytes  # the name was unset before export -p
    assert b"ATLAS_PLAIN" in snapshot_bytes  # ordinary state still persists
    assert read_generation(snapshot) == generation

    channel_bytes = channel.read_bytes()
    assert secret.encode() in channel_bytes

    registry = SecretHandoffRegistry()
    published = registry.publish(channel_bytes, token=read_generation(snapshot))
    assert published == generation
    declarations = registry.restore(published)

    restored = subprocess.run(
        [bash, "-c", _secret_restore_lines("0") + "; declare -p ATLAS_API_KEY"],
        input=declarations, capture_output=True, env=env, timeout=15,
    )
    assert secret.encode() in restored.stdout
    assert b"declare -x ATLAS_API_KEY" in restored.stdout

    with pytest.raises(UnknownSecretTokenError):
        registry.restore("0" * 32)  # wrong generation is refused, not defaulted


@pytest.mark.unit
def test_wrapper_sources_the_pinned_fd_and_closes_channels_for_the_command() -> None:
    generation = new_generation()
    script = _wrap_command_script(
        "echo hi",
        quoted_cwd="/tmp",
        quoted_snap="/tmp/snap",
        snap_tmp_template="/tmp/snap.tmp.XXXXXXXXXX",
        passthrough_names=(),
        snapshot_ready=True,
        cwd_marker="__MARK__",
        secret_fd="3",
        secret_names=("MY_CRED",),
        secret_gen=generation,
        secret_src="4",
        secret_restore="5",
    )
    assert "source /dev/fd/4 >/dev/null 2>&1 || true" in script
    assert "eval 'echo hi' 3>&- 4>&- 5<&-" in script
    assert ">&3" in script  # the re-dump keeps handing the next generation out
    # The snapshot path itself must not be sourced when the pinned fd is used, or a
    # newer publish could slip between the open and the source.
    assert 'source "/tmp/snap"' not in script and "source /tmp/snap" not in script
    assert script.rstrip().endswith("exit $__atlas_ec")


@pytest.mark.unit
def test_default_scripts_are_unchanged_when_the_channel_is_off() -> None:
    """Existing callers (no secret_fd) must keep the plain snapshot dump."""
    bootstrap = _snapshot_bootstrap_script(
        quoted_cwd="/tmp", quoted_snap="/tmp/snap",
        snap_tmp_template="/tmp/snap.tmp.XXXXXXXXXX", excluded_names=(), cwd_marker="__MARK__",
    )
    assert "__sgen=" not in bootstrap
    assert ">&3" not in bootstrap and "declare -p" not in bootstrap
    wrapper = _wrap_command_script(
        "echo hi", quoted_cwd="/tmp", quoted_snap="/tmp/snap",
        snap_tmp_template="/tmp/snap.tmp.XXXXXXXXXX", passthrough_names=(),
        snapshot_ready=True, cwd_marker="__MARK__",
    )
    assert "source /tmp/snap >/dev/null 2>&1 || true" in wrapper
    assert "eval 'echo hi'" in wrapper and "3>&-" not in wrapper
    assert "__sgen=" not in wrapper


@pytest.mark.unit
def test_default_snapshot_keeps_exports_across_real_commands(tmp_path) -> None:
    """End-to-end guard that the default (channel-off) snapshot still works."""
    if shutil.which("bash") is None:
        pytest.skip("bash is required for the snapshot probe")
    from atlas.engine.tools.environments.local import LocalEnvironment

    environment = LocalEnvironment(cwd=str(tmp_path), timeout=60)
    try:
        assert environment._snapshot_ready is True
        first = environment.execute("export ATLAS_PERSISTED=kept && echo one", timeout=60)
        assert first["returncode"] == 0 and "one" in first["output"]
        second = environment.execute("echo X=$ATLAS_PERSISTED", timeout=60)
        assert second["returncode"] == 0 and "X=kept" in second["output"]
    finally:
        environment.cleanup()
