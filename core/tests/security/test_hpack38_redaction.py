"""HPACK-38: the nineteen redaction dimensions, fail-closed egress, and the facade.

Every test feeds a realistic secret through the public redaction surface and asserts
zero plaintext survives. No mock library internals are patched; the only monkeypatching
is on this package's own module-level seams for the fail-closed requirement.
"""

from __future__ import annotations

import logging

import pytest

from atlas.security.redaction import (
    REDACTION_UNAVAILABLE,
    _PREFIX_RE,
    _PREFIX_SUBSTRINGS,
    clear_proxy_credentials,
    clear_secret_source_values,
    clear_vault_redaction_values,
    is_env_dump_command,
    mask_typed_browser_text,
    redact_approval_display,
    redact_atlas_home_paths,
    redact_for_egress,
    redact_headers,
    redact_proxy_credentials,
    redact_sensitive_text,
    redact_structured,
    redact_terminal_output,
    register_proxy_credential,
    register_redaction_patterns,
    register_secret_source_value,
    register_vault_redaction_value,
    sanitize_command_for_display,
)
from atlas.security.redaction import engine
from atlas.security.redaction.engine import RedactingFormatter
from atlas.security.redaction.dimensions.command_segments import _command_segments
from atlas.security.redaction.dimensions.db_url import redact_db_url_query_passwords
from atlas.security.redaction.dimensions.pattern_shape import _pattern_structure
from atlas.security.redaction.dimensions.vendors import _redact_discord_tokens

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_registries():
    """Every test starts and ends with empty exact-value / proxy / plugin registries."""
    clear_vault_redaction_values()
    clear_secret_source_values()
    clear_proxy_credentials()
    register_redaction_patterns([], source="test-reset")
    engine._reset_plugin_redaction_patterns()
    yield
    clear_vault_redaction_values()
    clear_secret_source_values()
    clear_proxy_credentials()
    engine._reset_plugin_redaction_patterns()


def _assert_gone(output: str, secret: str) -> None:
    assert secret not in output
    # The display mask keeps at most 6 head / 4 tail characters by design; a run of 8+
    # secret characters would be plaintext leaking through the mask.
    for size in range(8, len(secret) + 1):
        assert secret[:size] not in output, f"prefix of {size} chars leaked: {secret[:size]!r}"
        assert secret[-size:] not in output, f"suffix of {size} chars leaked: {secret[-size:]!r}"


# 1 ---------------------------------------------------------------------------
def test_dim01_approval_display_hides_invisible_content_and_secrets():
    # A bidi override and a zero-width joiner must become visible escapes in the approval copy.
    shown = sanitize_command_for_display("echo safe\u202ehidden\u200bend")
    assert "\u202e" not in shown and "\u200b" not in shown
    assert "\\u202e" in shown

    token = "abcdefghijklmnopqrstuvwxyz0123"
    out = redact_approval_display(f"curl -H 'Authorization: Bearer {token}' https://example.com")
    _assert_gone(out, token)


# 2 ---------------------------------------------------------------------------
def test_dim02_browser_typed_input_is_masked_even_without_a_key_shape():
    code = (
        "page.fill_input('#password', 'hunter2-browser')\n"
        "page.type_text('hunter2-browser')\n"
        "page.click('#submit')"
    )
    out = mask_typed_browser_text(code)
    assert "hunter2-browser" not in out
    assert "#password" in out and "#submit" in out
    # A snippet that does not parse still fails closed for the typed argument.
    broken = "page.fill_input('#password', 'hunter2-browser'"
    assert "hunter2-browser" not in mask_typed_browser_text(broken)


# 3 ---------------------------------------------------------------------------
def test_dim03_command_segments_and_env_dump_classification():
    assert _command_segments("cat .env | grep 'a|b'; echo ok") == ["cat .env", "grep 'a|b'", "echo ok"]
    assert is_env_dump_command("echo hi; env") is True
    assert is_env_dump_command("cat environment.txt") is False
    assert engine._command_reads_secret_file("cat .env") is True
    assert engine._command_reads_secret_file("cat src/app.py") is False


# 4 ---------------------------------------------------------------------------
def test_dim04_db_url_userinfo_query_and_connection_string_passwords():
    secret = "s3cret-db-pass"
    for text in (
        f"postgres://app:{secret}@db.example.com:5432/appdb",
        f"postgresql+psycopg2://app:{secret}@db/appdb",
        f"postgresql://db/appdb?user=app&password={secret}",
        f"Host=db;Username=app;Password={secret};Database=appdb",
        f'psql "host=db user=app password={secret} dbname=appdb"',
    ):
        out = redact_for_egress(text)
        _assert_gone(out, secret)
    assert "***" in redact_db_url_query_passwords(f"postgresql://db/app?password={secret}")
    # A pure f-string template is code, not a literal credential.
    template = 'dsn = f"postgresql://{user}:{password}@{host}/app"'
    assert "{password}" in redact_sensitive_text(template, force=True, code_file=True)


# 5 ---------------------------------------------------------------------------
def test_dim05_http_headers_text_and_mapping():
    secret = "opaque-header-key-9f3a"
    text = f"x-api-key: {secret}\nCookie: sid={secret}\nContent-Type: application/json"
    out = redact_for_egress(text)
    _assert_gone(out, secret)
    assert "Content-Type" in out

    headers = redact_headers({
        "Authorization": "Bearer abcdefghijklmnop",
        "X-Api-Key": secret,
        "Set-Cookie": f"sid={secret}",
        "Content-Type": "application/json",
        "X-Request-Id": "req-123",
    })
    assert headers["Authorization"] == "***"
    assert headers["X-Api-Key"] == "***"
    assert headers["Set-Cookie"] == "***"
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Request-Id"] == "req-123"


# 6 ---------------------------------------------------------------------------
def test_dim06_partial_private_keys_without_end_armor():
    body = "MIIEowIBAAKCAQEA1234567890abcdefghij"
    out = redact_for_egress(f"head:\n-----BEGIN RSA PRIVATE KEY-----\n{body}\n")
    _assert_gone(out, body)
    assert "[REDACTED PRIVATE KEY]" in out
    # A lone END armor line masks the body before it too.
    out_tail = redact_for_egress(f"{body}\n-----END RSA PRIVATE KEY-----")
    _assert_gone(out_tail, body)


# 7 ---------------------------------------------------------------------------
def test_dim07_registered_vault_values_are_scrubbed():
    secret = "Vault-Pass-9f3a2b"
    register_vault_redaction_value(secret)
    out = redact_for_egress(f"the page showed {secret} here")
    _assert_gone(out, secret)
    # Even with the redact_secrets preference off, vault values are a hard boundary.
    assert secret not in redact_sensitive_text(f"x {secret} y")
    clear_vault_redaction_values()
    assert secret in redact_for_egress(f"x {secret} y")


# 8 ---------------------------------------------------------------------------
def test_dim08_spaced_config_assignments():
    for text, secret in (
        ('db_password = "hunter2-spaced"', "hunter2-spaced"),
        ('api_key = "abcd1234efgh5678"', "abcd1234efgh5678"),
        ('token = "opaque-token-value-9f3a2b"', "opaque-token-value-9f3a2b"),
    ):
        out = redact_for_egress(text)
        _assert_gone(out, secret)
        assert "***" in out


# 9 ---------------------------------------------------------------------------
def test_dim09_structured_recursion_and_sensitive_field_names():
    payload = {
        "user": "alice",
        "password": "hunter2",  # short human password: key name alone must mask it
        "nested": {"api_key": "k1", "note": "ok"},
        "items": [{"authorization": "Bearer abcdefghijklmnop", "name": "x"}],
    }
    out = redact_structured(payload)
    assert out["user"] == "alice"
    assert out["password"] == "***"
    assert out["nested"]["api_key"] == "***"
    assert out["nested"]["note"] == "ok"
    assert out["items"][0]["authorization"] == "***"
    assert out["items"][0]["name"] == "x"
    assert "hunter2" not in str(out)
    # A top-level list and a bare string still go through the egress scrub.
    assert "sk-abc...1234" == redact_structured("sk-abcdefghijklmnop1234")


# 10 --------------------------------------------------------------------------
def test_dim10_credential_store_lines():
    secret = "hunter2-netrc"
    netrc = f"machine example.com login alice password {secret}"
    out = redact_sensitive_text(netrc, force=True, secret_file=True)
    _assert_gone(out, secret)
    assert "machine example.com" in out

    pgpass = "example.com:5432:appdb:appuser:hunter2-pgpass"
    out = redact_sensitive_text(pgpass, force=True, secret_file=True)
    _assert_gone(out, "hunter2-pgpass")

    npmrc = "//registry.npmjs.org/:_authToken=npm-opaque-token-9f3a2b"
    out = redact_sensitive_text(npmrc, force=True, secret_file=True)
    _assert_gone(out, "npm-opaque-token-9f3a2b")

    # Source-file classification keeps the netrc-shaped line readable (code_file carve-out).
    assert secret in redact_sensitive_text(netrc, force=True, code_file=True)


# 11 --------------------------------------------------------------------------
def test_dim11_control_and_zero_width_split_tokens():
    body = "defghij1234567890"
    out = redact_for_egress(f"ghp_abc\u200b{body}")
    assert body not in out
    assert "ghp_ab" in out  # the mask keeps a bounded head; the body is gone

    ansi = "\x1b[32msk-abcdefghijklmnop1234567890\x1b[0m"
    out = redact_for_egress(ansi)
    _assert_gone(out, "abcdefghijklmnop1234567890")


# 12 --------------------------------------------------------------------------
def test_dim12_pattern_shape_validation_and_known_prefixes():
    assert _pattern_structure("ab|.*")[0] is True
    assert _pattern_structure("ab(?:x|y)")[0] is False
    assert register_redaction_patterns(["ab|.*"], source="test") == 0
    assert register_redaction_patterns(["(a+)+"], source="test") == 0
    assert register_redaction_patterns(["a"], source="test") == 0
    assert register_redaction_patterns(["zztok_[A-Za-z0-9]{10,}"], source="test") == 1
    secret = "zztok_abcdefghij1234567890"
    assert secret not in redact_for_egress(secret)
    # The facade resolves the private matcher live, so plugin registrations are visible.
    from atlas.engine.agent.redact import _PREFIX_RE as live_prefix_re
    assert live_prefix_re.search(secret) is not None


# 13 --------------------------------------------------------------------------
def test_dim13_phone_policy_egress_vs_opt_out():
    phone = "+15551234567"
    assert phone not in redact_for_egress(f"call {phone} now")
    kept = redact_sensitive_text(f"call {phone} now", force=True, keep_phone_numbers=True)
    assert phone in kept
    # Default chat policy (no config opt-in) keeps numbers masked.
    assert "+155****4567" in redact_for_egress(f"call {phone} now")


# 14 --------------------------------------------------------------------------
def test_dim14_vendor_specific_tokens():
    discord = "MTIzNDU2Nzg5MDEyMzQ1Njc4.ABCDEF" + ".abcdefghijklmnopqrstuvwxyz1234"
    assert discord not in redact_for_egress(f"token {discord}")
    zhipu = "0123456789abcdef0123456789abcdef.SecretValue123456"
    assert zhipu not in redact_for_egress(f"key {zhipu}")
    # A dotted CamelCase identifier is not a Discord token (snowflake decode rejects it).
    identifier = "SomeVeryLongClassName.Config.AnotherLongAttributeName"
    assert _redact_discord_tokens(identifier, lambda token: "***") == identifier


# 15 --------------------------------------------------------------------------
def test_dim15_atlas_home_paths_in_diagnostic_text():
    win = r"C:\Users\alice\AppData\Local\Atlas\config.yaml"
    out = redact_atlas_home_paths(win)
    assert "alice" not in out and "Atlas" not in out
    assert "[atlas-home]" in out and out.endswith("config.yaml")
    posix = "/home/alice/.atlas/vault/secrets.json"
    out = redact_atlas_home_paths(posix)
    assert "alice" not in out and out.endswith("secrets.json")
    # Egress applies the home-path pass; ordinary tool output does not.
    assert "alice" not in redact_for_egress(win)
    assert "alice" in redact_sensitive_text(win, force=True, code_file=True)


# 16 --------------------------------------------------------------------------
def test_dim16_secret_source_values_are_scrubbed_by_exact_value():
    secret = "opaque-source-value-9f3a2b"
    register_secret_source_value(secret)
    out = redact_for_egress(f"echoed: {secret}")
    _assert_gone(out, secret)


# 17 --------------------------------------------------------------------------
def test_dim17_proxy_credentials():
    secret = "proxy-pass-9f3a2b"
    out = redact_for_egress(f"HTTPS_PROXY=http://proxyuser:{secret}@proxy.local:8080")
    _assert_gone(out, secret)
    assert "proxy.local" in out
    assert secret not in redact_proxy_credentials(f'proxy = "socks5://u:{secret}@host:1080"')
    # A registered opaque proxy token is masked by exact value.
    token = "sandbox-proxy-token-9f3a2b"
    register_proxy_credential(token)
    assert token not in redact_for_egress(f"proxy token {token}")
    # Web URL userinfo without proxy context keeps its documented pass-through.
    web = "https://oauthuser:oauthpass123@example.com/callback?code=xyz"
    assert "oauthpass123" in redact_for_egress(web)


# 18 --------------------------------------------------------------------------
def test_dim18_vault_login_prompt_classification():
    from atlas.security.secret_sources import classify_vault_login_request, is_login_or_password_prompt

    assert is_login_or_password_prompt("Please enter your password") is True
    assert is_login_or_password_prompt("请输入密码") is True
    assert is_login_or_password_prompt("The password was rejected; use /reset") is False
    assert is_login_or_password_prompt("Your favorite color?") is False
    verdict = classify_vault_login_request("Please enter your master password to unlock the vault")
    assert verdict["kind"] == "password_prompt"
    assert verdict["send_secret_in_chat"] is False
    assert "hunter2" not in str(verdict)
    hint = classify_vault_login_request("Open Atlas on this machine and unlock the vault there")
    assert hint["kind"] == "local_login_hint"
    # Even inside a login prompt, an embedded key never survives egress.
    token = "abcdefghijklmnopqrstuvwxyz0123"
    out = redact_for_egress(f"Please enter your password (last: Bearer {token})")
    _assert_gone(out, token)


# 19 --------------------------------------------------------------------------
def test_dim19_env_dump_command_output():
    secret = "abcdefghij1234567890TOKEN"
    out = redact_terminal_output(f"MY_SERVICE_TOKEN={secret}", "env")
    assert secret not in out
    assert "MY_SERVICE_TOKEN=" in out
    # A code-file command keeps source assignments readable.
    assert redact_terminal_output("MAX_TOKENS = 100", "python -m pytest") == "MAX_TOKENS = 100"
    assert redact_terminal_output(f"MY_SERVICE_TOKEN={secret}", "env | sort") != ""


# fail-closed / compatibility --------------------------------------------------
SCHEME_BODY = "abcdefghijklmnopqrstuvwxyz0123456789"


@pytest.mark.parametrize(
    "name,text,secret",
    [
        ("colon", f"credential: Bearer {SCHEME_BODY}", SCHEME_BODY),
        ("equals", f"credential=Bearer {SCHEME_BODY}", SCHEME_BODY),
        ("json_double", f'"credential": "Bearer {SCHEME_BODY}"', SCHEME_BODY),
        ("json_single", f"'credential': 'Bearer {SCHEME_BODY}'", SCHEME_BODY),
        ("api_key_spaced", f"api_key = Bearer {SCHEME_BODY}", SCHEME_BODY),
        ("basic_colon", "password: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        ("basic_equals", "password = Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        ("tab_sep", f"credential:\tBearer\t{SCHEME_BODY}", SCHEME_BODY),
        ("uppercase", f"CREDENTIAL: BEARER {SCHEME_BODY}", SCHEME_BODY),
        ("token_scheme", f"credential: Token {SCHEME_BODY}", SCHEME_BODY),
        ("digest_scheme", f"credential: Digest {SCHEME_BODY}", SCHEME_BODY),
        ("quoted_value", f'credential: "Bearer {SCHEME_BODY}"', SCHEME_BODY),
        ("line_end", f"credential: Bearer {SCHEME_BODY}", SCHEME_BODY),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_scheme_prefixed_assignment_value_masks_the_whole_credential(name, text, secret):
    """Bearer/Basic/Token/Digest + credential is one value, not just the scheme word.

    The generic assignment passes capture a single whitespace-delimited token; before the
    fix they masked only ``Bearer``/``Basic`` and the credential body survived (and the
    bearer residue sweep could not match the already-eaten label).
    """
    out = redact_for_egress(text)
    assert secret not in out
    assert secret[:16] not in out
    assert secret[-16:] not in out
    # The assignment key stays readable; only the credential material is gone.
    assert "credential" in out.lower() or "api_key" in out.lower() or "password" in out.lower()


def test_scheme_assignment_does_not_over_redact_prose():
    assert redact_for_egress("the bearer of bad news") == "the bearer of bad news"
    assert redact_for_egress("Bearer bonds are a safe asset") == "Bearer bonds are a safe asset"
    # A non-assignment sentence keeps its surrounding text; only the credential goes.
    out = redact_for_egress(f"the token is Bearer {SCHEME_BODY}")
    assert SCHEME_BODY not in out and "the token is" in out
    assert f"Authorization: Bearer {SCHEME_BODY}".replace(SCHEME_BODY, "") in redact_for_egress(
        f"Authorization: Bearer {SCHEME_BODY}"
    )


def test_egress_fails_closed_when_the_engine_raises(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("injected redactor failure")

    monkeypatch.setattr(engine, "redact_sensitive_text", boom)
    out = redact_for_egress("password=hunter2")
    assert out == REDACTION_UNAVAILABLE
    assert "hunter2" not in out


def test_egress_fails_closed_when_an_internal_pass_raises(monkeypatch):
    def boom(text):
        raise ValueError("injected dimension failure")

    monkeypatch.setattr(engine, "_redact_bare_password_assignments", boom)
    out = redact_for_egress('x password="hunter2"')
    assert out == REDACTION_UNAVAILABLE
    assert "hunter2" not in out


def test_legacy_module_is_a_facade_over_the_new_engine():
    import atlas.engine.agent.redact as legacy

    assert legacy.redact_sensitive_text is engine.redact_sensitive_text
    assert legacy.redact_for_egress is engine.redact_for_egress
    assert legacy.redact_terminal_output is engine.redact_terminal_output
    assert legacy.redact_cdp_url is engine.redact_cdp_url
    assert legacy.register_redaction_patterns is engine.register_redaction_patterns
    assert legacy.register_vault_redaction_value is engine.register_vault_redaction_value
    assert legacy.RedactingFormatter is RedactingFormatter
    assert _PREFIX_RE is not None and _PREFIX_SUBSTRINGS
    assert legacy._PREFIX_RE.pattern == engine._PREFIX_RE.pattern
    secret = "ghp_abcdefghij1234567890"
    assert legacy.redact_sensitive_text(secret, force=True) == engine.redact_sensitive_text(secret, force=True)


def test_redacting_formatter_redacts_log_records():
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="token is ghp_abcdefghij1234567890", args=(), exc_info=None,
    )
    out = RedactingFormatter("%(message)s").format(record)
    assert "ghp_abcdefghij1234567890" not in out
    assert "ghp_ab" in out


def test_no_plaintext_when_redaction_is_disabled_by_preference(monkeypatch):
    # Vault and secret-source values stay scrubbed even with the explicit opt-out.
    monkeypatch.setattr(engine, "_REDACT_ENABLED", False)
    monkeypatch.setattr(engine, "_redact_enabled", lambda: False)
    secret = "Vault-Pass-9f3a2b"
    register_vault_redaction_value(secret)
    assert secret not in redact_sensitive_text(f"x {secret} y")
    # The forced egress path ignores the preference entirely.
    assert "ghp_abcdefghij1234567890" not in redact_for_egress("ghp_abcdefghij1234567890")