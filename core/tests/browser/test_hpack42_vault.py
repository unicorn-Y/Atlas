"""HPACK-42: model-blind vault fills against real Chromium and real secrets.

The browser tests use headless Chromium over real loopback HTTP pages: the
password is typed into a real DOM input, the returned result is asserted to
contain no plaintext, and the in-page origin guard is executed for real.  The
credential store is the real ``atlas.secrets_store`` writing its encrypted
fallback into the suite's temporary data root (the OS keyring is disabled for
the test so no operator credential is touched).
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest

from atlas.browser_use.vault import (
    MappingVaultStore,
    ObjectPageBackend,
    PlaywrightPageBackend,
    Vault,
    VaultError,
    build_fill_script,
    normalize_origin,
)

pytestmark = pytest.mark.unit

PASSWORD = "Correct-Horse-Battery-42!"
USERNAME = "alice@example.com"
LABEL = "Acme login"

LOGIN_HTML = """<!doctype html>
<html><head><title>Sign in</title></head><body>
  <h1>Sign in</h1>
  <form method="post" action="/submit">
    <label for="username">User</label>
    <input id="username" name="username" type="text" autocomplete="username">
    <label for="password">Password</label>
    <input id="password" name="password" type="password">
    <button type="submit">Sign in</button>
  </form>
</body></html>"""

NO_PASSWORD_HTML = """<!doctype html>
<html><head><title>Newsletter</title></head><body>
  <form><input id="email" name="email" type="email"></form>
</body></html>"""


def _installed_chromium() -> str | None:
    """Locate the operator's Playwright cache despite the redirected LOCALAPPDATA."""
    base = os.environ.get("HOMEDRIVE", "C:") + os.environ.get("HOMEPATH", "")
    patterns = [
        base
        + r"\AppData\Local\ms-playwright\chromium_headless_shell-*"
        r"\chrome-headless-shell-win64\chrome-headless-shell.exe",
        base + r"\AppData\Local\ms-playwright\chromium-*\chrome-win64\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
        + r"\chromium-*\chrome-win64\chrome.exe",
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[-1]
    return None


# ---------------------------------------------------------------------------
# Loopback HTTP pages
# ---------------------------------------------------------------------------
@contextmanager
def _serve(pages: dict[str, str]) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            body = pages.get(urlsplit(self.path).path)
            if body is None:
                self.send_error(404)
                return
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.fixture(scope="module")
def login_sites() -> Iterator[tuple[str, str]]:
    with _serve({"/login": LOGIN_HTML}) as first:
        with _serve({"/login": LOGIN_HTML, "/no-password": NO_PASSWORD_HTML}) as second:
            yield first, second


@pytest.fixture(scope="module")
def chromium() -> Iterator[Any]:
    playwright = pytest.importorskip("playwright.sync_api")
    manager = None
    browser = None
    try:
        manager = playwright.sync_playwright().start()
        browser = manager.chromium.launch(
            headless=True, executable_path=_installed_chromium()
        )
    except Exception as exc:  # noqa: BLE001 - a missing binary is a documented skip
        if browser is not None:
            browser.close()
        if manager is not None:
            manager.stop()
        pytest.skip(f"Playwright Chromium 不可用：{type(exc).__name__}: {exc}")
    try:
        yield browser
    finally:
        browser.close()
        manager.stop()


@pytest.fixture
def vault_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Real ``secrets_store`` on its encrypted-file fallback, with clean-up."""
    from atlas import secrets_store

    monkeypatch.setattr(secrets_store, "_keyring", lambda: None)
    created: list[str] = []

    def setup(
        *,
        origin: str,
        handle: str | None = None,
        password: str = PASSWORD,
        username: str = USERNAME,
        label: str = LABEL,
    ) -> str:
        handle_text = handle or uuid.uuid4().hex[:10].upper()
        values = {
            Vault.secret_name(handle_text, "password"): password,
            Vault.secret_name(handle_text, "origin"): origin,
        }
        if username:
            values[Vault.secret_name(handle_text, "username")] = username
        if label:
            values[Vault.secret_name(handle_text, "label")] = label
        for name, value in values.items():
            secrets_store.set_secret(name, value)
            created.append(name)
        return handle_text

    yield setup
    for name in created:
        from atlas import secrets_store as store

        store.delete_secret(name)


def _mapping_store(origin: str, handle: str = "ACME") -> MappingVaultStore:
    return MappingVaultStore(
        {
            Vault.secret_name(handle, "password"): PASSWORD,
            Vault.secret_name(handle, "origin"): origin,
            Vault.secret_name(handle, "username"): USERNAME,
            Vault.secret_name(handle, "label"): LABEL,
        }
    )


class FixedFillBackend:
    """Duck-typed page backend: records the JS argument and answers like the page."""

    name = "fixed-fill"

    def __init__(self, url: str, *, filled: list[str] | None = None) -> None:
        self._url = url
        self._filled = list(filled or ["username", "password"])
        self.calls: list[dict[str, Any]] = []

    def current_url(self) -> str:
        return self._url

    def evaluate(self, script: str, arg: Any = None) -> dict[str, Any]:
        self.calls.append(dict(arg or {}))
        return {
            "nonce": str((arg or {}).get("nonce") or ""),
            "filled": list(self._filled),
            "has_identifier_field": True,
        }


class ExplodingBackend:
    """Its error text quotes the secret; the vault result must not."""

    name = "exploding"

    def __init__(self, url: str) -> None:
        self._url = url

    def current_url(self) -> str:
        return self._url

    def evaluate(self, script: str, arg: Any = None) -> dict[str, Any]:
        raise RuntimeError(f"page failure while writing {arg['password']}")


class AsyncFillBackend:
    name = "async-fill"

    def __init__(self, url: str) -> None:
        self._url = url
        self.calls: list[dict[str, Any]] = []

    def current_url(self) -> str:
        return self._url

    async def evaluate(self, script: str, arg: Any = None) -> dict[str, Any]:
        self.calls.append(dict(arg or {}))
        return {
            "nonce": str((arg or {}).get("nonce") or ""),
            "filled": ["password"],
            "has_identifier_field": False,
        }


# ---------------------------------------------------------------------------
# Metadata / list contract
# ---------------------------------------------------------------------------
def test_list_items_exposes_handle_metadata_but_never_the_password(
    vault_store: Any, login_sites: tuple[str, str]
) -> None:
    origin, _other = login_sites
    handle = vault_store(origin=origin)

    items = Vault().list_items()
    item = next(entry for entry in items if entry["handle"] == handle)
    assert set(item) == {"handle", "label", "origin", "kind", "has_username", "username"}
    assert item["kind"] == "login"
    assert item["label"] == LABEL
    assert item["origin"] == normalize_origin(origin)
    assert item["has_username"] is True
    assert item["username"] == USERNAME
    rendered = json.dumps(items, ensure_ascii=False)
    assert PASSWORD not in rendered
    assert "password" not in rendered.lower()


def test_describe_is_plaintext_free(vault_store: Any, login_sites: tuple[str, str]) -> None:
    origin, _other = login_sites
    vault_store(origin=origin)
    description = json.dumps(Vault().describe(), ensure_ascii=False)
    assert PASSWORD not in description
    assert USERNAME not in description


# ---------------------------------------------------------------------------
# Real Chromium fill
# ---------------------------------------------------------------------------
def test_real_chromium_fill_writes_the_form_and_returns_no_plaintext(
    chromium: Any, login_sites: tuple[str, str], vault_store: Any
) -> None:
    origin, _other = login_sites
    handle = vault_store(origin=origin)
    vault = Vault()
    page = chromium.new_page()
    try:
        page.goto(origin + "/login", wait_until="domcontentloaded", timeout=30_000)
        result = vault.fill(PlaywrightPageBackend(page), handle)

        assert result == {
            "success": True,
            "kind": "login",
            "origin": normalize_origin(origin),
            "filled_fields": ["username", "password"],
            "identifier_filled": True,
        }
        readback = page.evaluate(
            "() => ({ user: document.querySelector('#username').value,"
            " password: document.querySelector('#password').value })"
        )
        assert readback == {"user": USERNAME, "password": PASSWORD}

        # The secret is in the page, never in any value this batch returns.
        assert PASSWORD not in json.dumps(result, ensure_ascii=False)
        assert PASSWORD not in json.dumps(vault.describe(), ensure_ascii=False)
        assert PASSWORD not in repr(result)
        assert PASSWORD not in repr(vault.describe())
        vault.assert_no_plaintext(result, where="fill result")

        # Registered bytes: a snapshot that echoes the field is scrubbed.
        scrubbed = vault.scrub(
            {"snapshot": f"field value = {readback['password']}", "note": "ok"}
        )
        assert PASSWORD not in json.dumps(scrubbed, ensure_ascii=False)
        assert f"{{{{secret:{Vault.secret_name(handle, 'password')}}}}}" in scrubbed["snapshot"]
        assert scrubbed["note"] == "ok"
        assert vault.scrub_result({"raw": PASSWORD})["raw"] == (
            f"{{{{secret:{Vault.secret_name(handle, 'password')}}}}}"
        )
        assert vault.describe()["registered_secrets"] == 1
    finally:
        page.close()


def test_real_chromium_origin_mismatch_refuses_and_writes_nothing(
    chromium: Any, login_sites: tuple[str, str], vault_store: Any
) -> None:
    origin, other = login_sites
    handle = vault_store(origin=origin)
    vault = Vault()
    page = chromium.new_page()
    try:
        page.goto(other + "/login", wait_until="domcontentloaded", timeout=30_000)
        result = vault.fill(PlaywrightPageBackend(page), handle)
        assert result["success"] is False
        assert result["code"] == "VAULT_ORIGIN_MISMATCH"
        assert PASSWORD not in json.dumps(result, ensure_ascii=False)
        assert page.evaluate("document.querySelector('#password').value") == ""
        assert page.evaluate("document.querySelector('#username').value") == ""
        assert vault.describe()["registered_secrets"] == 0
    finally:
        page.close()


def test_real_chromium_script_reasserts_origin_inside_the_page(chromium: Any) -> None:
    from atlas.browser_use.vault import FILL_SCRIPT

    with _serve({"/login": LOGIN_HTML}) as origin:
        page = chromium.new_page()
        try:
            page.goto(origin + "/login", wait_until="domcontentloaded", timeout=30_000)
            answer = page.evaluate(
                build_fill_script(),
                {
                    "nonce": "n-123",
                    "origin": "http://127.0.0.1:1",  # deliberately wrong
                    "username": "mallory",
                    "password": "dummy-not-a-secret",
                    "want_identifier": True,
                },
            )
            assert answer == {
                "nonce": "n-123",
                "refused": "origin_changed",
                "found": normalize_origin(origin),
            }
            assert page.evaluate("document.querySelector('#password').value") == ""
            assert page.evaluate("document.querySelector('#username').value") == ""
            assert "password" not in answer
            assert FILL_SCRIPT == build_fill_script()
        finally:
            page.close()


def test_real_chromium_page_without_a_password_field_is_refused(
    chromium: Any, login_sites: tuple[str, str], vault_store: Any
) -> None:
    _origin, other = login_sites
    handle = vault_store(origin=other)
    page = chromium.new_page()
    try:
        page.goto(other + "/no-password", wait_until="domcontentloaded", timeout=30_000)
        result = Vault().fill(PlaywrightPageBackend(page), handle)
        assert result["success"] is False
        assert result["code"] == "VAULT_NO_PASSWORD_FIELD"
        assert page.evaluate("document.querySelector('#email').value") == ""
    finally:
        page.close()


# ---------------------------------------------------------------------------
# Backend boundary / zero-plaintext proofs without a browser
# ---------------------------------------------------------------------------
def test_object_backend_is_fail_closed_without_evaluate() -> None:
    with pytest.raises(VaultError) as info:
        ObjectPageBackend(object())
    assert info.value.code == "VAULT_BACKEND_UNAVAILABLE"


def test_object_backend_accepts_a_mapping_handle_and_fills() -> None:
    origin = "http://127.0.0.1:1234"
    vault = Vault(store=_mapping_store(origin))
    fixed = FixedFillBackend(origin + "/login")
    backend = ObjectPageBackend(
        {"evaluate": fixed.evaluate, "url": origin + "/login"}, name="plugin"
    )
    result = vault.fill(backend, "ACME")
    assert result["success"] is True
    assert result["filled_fields"] == ["username", "password"]
    assert result["identifier_filled"] is True
    assert PASSWORD not in json.dumps(result)


def test_fill_passes_the_secret_as_an_argument_not_as_script_text() -> None:
    origin = "http://127.0.0.1:2345"
    vault = Vault(store=_mapping_store(origin))
    backend = FixedFillBackend(origin + "/login")
    result = vault.fill(backend, "ACME")

    assert result["success"] is True
    assert len(backend.calls) == 1
    argument = backend.calls[0]
    assert argument["password"] == PASSWORD  # proves the value reached the page call
    assert argument["username"] == USERNAME
    assert argument["origin"] == origin
    assert argument["want_identifier"] is True
    assert argument["nonce"]
    # No secret in the result tree.
    assert PASSWORD not in json.dumps(result, ensure_ascii=False)


def test_backend_exception_text_is_never_returned_and_the_buffer_is_zeroized() -> None:
    origin = "http://127.0.0.1:3456"
    vault = Vault(store=_mapping_store(origin))
    result = vault.fill(ExplodingBackend(origin + "/login"), "ACME")
    assert result["success"] is False
    assert result["code"] == "VAULT_FILL_FAILED"
    assert PASSWORD not in json.dumps(result, ensure_ascii=False)
    assert vault.describe()["registered_secrets"] == 0
    # Nothing was registered, so scrub is a no-op and the page error never escaped.
    assert vault.scrub(PASSWORD) == PASSWORD


def _run_in_fresh_loop(coroutine: Any) -> Any:
    """Run a coroutine on a private thread loop.

    Playwright's module fixture keeps an event loop alive in the main thread
    for the whole module, so ``asyncio.run`` is unavailable there; the async
    backend itself is thread-agnostic.
    """
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(coroutine)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout=15.0)
    assert not thread.is_alive(), "async fill did not finish"
    if "error" in box:
        raise box["error"]
    return box["value"]


def test_async_backend_uses_fill_async_and_sync_refuses_it() -> None:
    origin = "http://127.0.0.1:4567"
    vault = Vault(store=_mapping_store(origin))
    backend = AsyncFillBackend(origin + "/login")

    result = _run_in_fresh_loop(vault.fill_async(backend, "ACME"))
    assert result["success"] is True
    assert result["filled_fields"] == ["password"]
    assert result["identifier_filled"] is False
    assert backend.calls[0]["want_identifier"] is True
    assert PASSWORD not in json.dumps(result)

    sync_result = vault.fill(AsyncFillBackend(origin + "/login"), "ACME")
    assert sync_result["success"] is False
    assert sync_result["code"] == "VAULT_ASYNC_REQUIRED"


def test_unknown_handle_and_missing_origin_are_fixed_refusals() -> None:
    origin = "http://127.0.0.1:5678"
    vault = Vault(store=MappingVaultStore())
    backend = FixedFillBackend(origin + "/login")
    unknown = vault.fill(backend, "NOPE")
    assert unknown["code"] == "VAULT_ITEM_UNKNOWN"

    no_origin = Vault(
        store=MappingVaultStore(
            {Vault.secret_name("X", "password"): PASSWORD}
        )
    )
    result = no_origin.fill(FixedFillBackend(origin + "/login"), "X")
    assert result["code"] == "VAULT_ORIGIN_UNKNOWN"
    assert backend.calls == []


def test_forget_and_zeroize_remove_the_redaction_registry() -> None:
    origin = "http://127.0.0.1:6789"
    vault = Vault(store=_mapping_store(origin, handle="ZED"))
    assert vault.fill(FixedFillBackend(origin + "/login"), "ZED")["success"] is True
    assert vault.contains_secret(PASSWORD) is True
    assert vault.scrub(PASSWORD) == "{{secret:BROWSER.LOGIN.ZED.PASSWORD}}"

    assert vault.forget("ZED") == 1
    assert vault.contains_secret(PASSWORD) is False
    assert vault.scrub(PASSWORD) == PASSWORD

    assert vault.fill(FixedFillBackend(origin + "/login"), "ZED")["success"] is True
    vault.zeroize()
    assert vault.describe()["registered_secrets"] == 0
    assert vault.scrub(PASSWORD) == PASSWORD
