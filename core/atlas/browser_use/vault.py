"""Model-blind browser vault: server-side login fills with a zero-plaintext result.

The credential never enters the model's context.  ``list_items`` exposes only a
handle, label, bound origin and the login *identifier* (a username is not a
secret); ``fill`` resolves the password from :mod:`atlas.secrets_store` inside
this process, hands it to the page as an evaluated-JS **argument** (never as
script text, so it cannot reach argv, a log line or an exception message), and
answers with counts only::

    {"success": True, "kind": "login", "origin": "<origin>",
     "filled_fields": ["username", "password"], "identifier_filled": True}

Four independent guards stand between a credential and the page:

1. **Exact origin binding.**  The item's ``…ORIGIN`` entry must equal the page's
   scheme+host+port exactly.  It is checked here *before* the password is
   resolved and re-asserted synchronously inside the fill script immediately
   before the write (``location.origin !== expected`` -> refuse), so a
   navigation between the two reads cannot carry the value to another site.
2. **Argument passing.**  The secret travels in the JS argument object, never in
   the source string; a page exception is answered in-page with a fixed marker
   and the backend's error text is never echoed.
3. **Zeroizable buffer.**  The resolved password lives in a
   :class:`atlas.credentials.secrets.SecretBuffer`; a failed fill zeroizes it.
4. **Redaction boundary.**  A successful fill registers the exact bytes with
   this vault's redactor (a ``scrub`` / ``scrub_result`` pair), so a later
   snapshot, dialog message or screenshot path that happens to echo them is
   replaced by ``{{secret:…}}`` before it can leave the process.

The vault owns no browser; :class:`PlaywrightPageBackend` adapts a real
Playwright ``Page`` (sync or async API), :class:`ObjectPageBackend` wraps any
duck-typed handle with an ``evaluate`` callable and fails closed otherwise.
Wiring for a model-facing tool lives outside this module (see the batch report).
"""

from __future__ import annotations

import inspect
import logging
import re
import secrets
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

#: Secret-name namespace: ``browser.login.<HANDLE>.<FIELD>``.
NAME_PREFIX = "BROWSER.LOGIN."
FIELDS = ("username", "password", "origin", "label")
KIND_LOGIN = "login"

# A handle is a path segment inside a secret name: the allowlist of
# ``atlas.secrets_store`` leaves letters, digits, dot, underscore and hyphen.
# Dots are reserved for the field separator, so a handle may not contain one.
_HANDLE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

_FILLED_FIELDS = ("username", "password")

#: Fixed diagnostics.  A failure result carries one of these verbatim; it never
#: quotes a credential, a page error, or a backend traceback.
_ERROR_MESSAGES: dict[str, str] = {
    "VAULT_ITEM_UNKNOWN": "没有该 handle 对应的登录条目。",
    "VAULT_ORIGIN_UNKNOWN": "无法确定条目绑定的 origin 或当前页面的 origin，已拒绝填充。",
    "VAULT_ORIGIN_MISMATCH": "当前页面 origin 与条目绑定的 origin 不一致，已拒绝填充。",
    "VAULT_ORIGIN_CHANGED": "页面在填充过程中跳转，凭据未写入。",
    "VAULT_SECRET_MISSING": "条目缺少密码，已拒绝填充。",
    "VAULT_NO_PASSWORD_FIELD": "当前页面没有唯一的可见密码字段，未填充。",
    "VAULT_FILL_FAILED": "填充失败，凭据未写入。",
    "VAULT_BACKEND_UNAVAILABLE": "页面后端不可用或不支持 evaluate，已拒绝填充。",
    "VAULT_ASYNC_REQUIRED": "事件循环运行中不能使用同步 fill()，请改用 fill_async()。",
    "VAULT_LIST_FAILED": "读取凭据列表失败。",
}


class VaultError(RuntimeError):
    """One refused vault operation with a stable code and a fixed message."""

    def __init__(self, code: str, *, detail: str | None = None) -> None:
        self.code = str(code)
        self.message = _ERROR_MESSAGES.get(self.code, _ERROR_MESSAGES["VAULT_FILL_FAILED"])
        # ``detail`` is diagnostics-only (never rendered); callers must not put a
        # credential in it either.
        self.detail = detail or ""
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {"success": False, "code": self.code, "error": self.message}

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}({self.code!r})"


# ---------------------------------------------------------------------------
# Origin normalisation
# ---------------------------------------------------------------------------
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_origin(value: object) -> str | None:
    """Return ``scheme://host[:port]`` or ``None`` for a non-web/invalid URL.

    The same function normalises the stored binding and the live page URL, so
    the equality test is a real origin comparison rather than a string prefix
    check.  Credentials, paths, queries and fragments are dropped; the default
    port is omitted exactly like ``location.origin`` does it.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    if not host:
        return None
    shown_host = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{shown_host}:{port}"
    return f"{scheme}://{shown_host}"


# ---------------------------------------------------------------------------
# Page backends (duck-typed: drivers.py stays untouched)
# ---------------------------------------------------------------------------
_UNSET = object()


@runtime_checkable
class VaultPageBackend(Protocol):
    """The minimal page surface a fill needs.

    ``evaluate`` may be synchronous (Playwright's sync API, a plugin REST
    bridge) or return an awaitable (Playwright's async API); both are accepted.
    ``current_url``/``origin``/``url`` is read defensively to bind the origin.
    """

    name: str

    def evaluate(self, script: str, arg: Any = None) -> Any: ...


class PlaywrightPageBackend:
    """Adapter for a real Playwright ``Page`` (sync or async API)."""

    def __init__(self, page: Any, *, name: str = "playwright") -> None:
        if page is None or not callable(getattr(page, "evaluate", None)):
            raise VaultError("VAULT_BACKEND_UNAVAILABLE")
        self._page = page
        self.name = name

    @property
    def page(self) -> Any:
        """The wrapped Page, for a supervisor's dialog/frame/screenshot use."""
        return self._page

    def evaluate(self, script: str, arg: Any = _UNSET) -> Any:
        if arg is _UNSET:
            return self._page.evaluate(script)
        return self._page.evaluate(script, arg)

    def current_url(self) -> str:
        return str(getattr(self._page, "url", "") or "")

    def screenshot(self, path: str, *, full_page: bool = False) -> Any:
        return self._page.screenshot(path=str(path), type="png", full_page=bool(full_page))

    def frames(self) -> list[Any]:
        return list(getattr(self._page, "frames", []) or [])

    def on_dialog(self, handler: Any) -> None:
        on = getattr(self._page, "on", None)
        if not callable(on):
            raise VaultError("VAULT_BACKEND_UNAVAILABLE")
        on("dialog", handler)


class ObjectPageBackend:
    """Fail-closed wrapper around a plugin/rest page handle.

    The handle may be an object with a callable ``evaluate`` attribute or a
    mapping with an ``"evaluate"`` entry.  Anything else is refused at
    construction: there is no silent fallback and no invented transport.
    """

    def __init__(self, handle: Any, *, name: str = "object", url: str = "") -> None:
        evaluate = (
            handle.get("evaluate")
            if isinstance(handle, Mapping)
            else getattr(handle, "evaluate", None)
        )
        if not callable(evaluate):
            raise VaultError("VAULT_BACKEND_UNAVAILABLE")
        self._handle = handle
        self._evaluate = evaluate
        self._url = str(url or "")
        self.name = name

    @property
    def handle(self) -> Any:
        return self._handle

    def evaluate(self, script: str, arg: Any = _UNSET) -> Any:
        if arg is _UNSET:
            return self._evaluate(script)
        return self._evaluate(script, arg)

    def current_url(self) -> str:
        if self._url:
            return self._url
        source = self._handle
        if isinstance(source, Mapping):
            return str(source.get("url") or source.get("origin") or "")
        return str(getattr(source, "url", "") or getattr(source, "origin", "") or "")


def _has_evaluate(backend: Any) -> bool:
    return callable(getattr(backend, "evaluate", None))


async def backend_origin(backend: Any) -> str | None:
    """The live page origin (normalised) or ``None`` when it cannot be read."""
    for attribute in ("origin", "current_url", "url"):
        source = getattr(backend, attribute, None)
        if source is None:
            continue
        try:
            value = source() if callable(source) else source
            if inspect.isawaitable(value):
                value = await value
        except Exception as exc:  # noqa: BLE001 - an unreadable origin is a refusal
            log.debug("vault.origin_read_failed", extra={"error_type": type(exc).__name__})
            continue
        origin = normalize_origin(value)
        if origin:
            return origin
    return None


def backend_origin_sync(backend: Any) -> str | None:
    """Synchronous origin read.

    Playwright's sync API runs an asyncio loop in the calling thread, so this
    path must not use ``asyncio.run``.  A coroutine-returning accessor is a
    typed async refusal, never an accidental block.
    """
    for attribute in ("origin", "current_url", "url"):
        source = getattr(backend, attribute, None)
        if source is None:
            continue
        try:
            value = source() if callable(source) else source
        except Exception as exc:  # noqa: BLE001 - an unreadable origin is a refusal
            log.debug("vault.origin_read_failed", extra={"error_type": type(exc).__name__})
            continue
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise VaultError("VAULT_ASYNC_REQUIRED")
        origin = normalize_origin(value)
        if origin:
            return origin
    return None


# ---------------------------------------------------------------------------
# The fill script
# ---------------------------------------------------------------------------
# The script is an arrow function evaluated with ONE argument object.  The
# password is a property of that argument; it never becomes part of this
# source text.  It answers synchronously (no awaitPromise), catches every page
# exception into a fixed marker, and re-asserts the bound origin immediately
# before the write.
FILL_SCRIPT = r"""
(arg) => {
  const failed = () => ({ vault_marker: true, vault_failed: true });
  try {
    if (!arg || typeof arg !== "object") return failed();
    if (location.origin !== String(arg.origin || "")) {
      return { nonce: String(arg.nonce || ""), refused: "origin_changed",
               found: String(location.origin || "") };
    }
    const visible = (el) => {
      if (!el || el.disabled || el.readOnly) return false;
      const style = window.getComputedStyle(el);
      if (!style || style.visibility === "hidden" || style.display === "none") return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };
    const setValue = (el, value) => {
      const proto = el instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
      if (descriptor && descriptor.set) descriptor.set.call(el, value);
      else el.value = value;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    };
    const passwords = Array.from(document.querySelectorAll("input[type=password]")).filter(visible);
    if (passwords.length !== 1) {
      return { nonce: String(arg.nonce || ""), refused: "password_field_ambiguous",
               count: passwords.length };
    }
    const passwordEl = passwords[0];
    const form = passwordEl.form || null;
    const scope = form || document;
    const excluded = ["password", "hidden", "submit", "button", "checkbox", "radio",
                      "file", "image", "reset"];
    const candidates = Array.from(scope.querySelectorAll("input")).filter((el) =>
      visible(el) && el !== passwordEl &&
      excluded.indexOf(String(el.type || "").toLowerCase()) < 0);
    const attr = (el, name) => String(el.getAttribute(name) || "").toLowerCase();
    const hint = (el) => (String(el.name || "") + " " + String(el.id || "") + " " +
      String(el.getAttribute("placeholder") || "") + " " +
      String(el.getAttribute("aria-label") || "")).toLowerCase();
    const usernameEl =
      candidates.find((el) => attr(el, "autocomplete").indexOf("username") >= 0) ||
      candidates.find((el) => String(el.type || "").toLowerCase() === "email") ||
      candidates.find((el) => attr(el, "autocomplete").indexOf("email") >= 0) ||
      candidates.find((el) => /user|email|login|account/.test(hint(el))) ||
      (form && candidates.length === 1 ? candidates[0] : null);
    const filled = [];
    if (arg.want_identifier && arg.username && usernameEl) {
      setValue(usernameEl, String(arg.username));
      filled.push("username");
    }
    setValue(passwordEl, String(arg.password));
    filled.push("password");
    return { nonce: String(arg.nonce || ""), filled: filled, has_identifier_field: !!usernameEl };
  } catch (error) {
    return failed();
  }
}
"""


def build_fill_script() -> str:
    """The exact script passed to ``evaluate`` (exposed for tests/audits)."""
    return FILL_SCRIPT


# ---------------------------------------------------------------------------
# Credential stores
# ---------------------------------------------------------------------------
@runtime_checkable
class VaultStore(Protocol):
    """Read-only named-secret source; names are upper-cased by convention."""

    def list_names(self) -> Iterable[str]: ...

    def get(self, name: str) -> str | None: ...


class AtlasSecretsStore:
    """The default store: Atlas's keyring / encrypted-file secrets store."""

    def list_names(self) -> list[str]:
        from atlas import secrets_store

        return [str(item.get("name") or "") for item in secrets_store.list_secrets()]

    def get(self, name: str) -> str | None:
        from atlas import secrets_store

        try:
            return secrets_store.resolve_secret(name)
        except Exception as exc:  # noqa: BLE001 - an unreadable store is a missing value
            log.debug("vault.store_read_failed", extra={"error_type": type(exc).__name__})
            return None


class MappingVaultStore:
    """An in-memory store for tests and callers that bring their own vault.

    Production reads go through :class:`AtlasSecretsStore`; this one exists so a
    caller can hand the vault a snapshot without touching the process-wide
    secret store.
    """

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = {str(name).upper(): str(value) for name, value in (values or {}).items()}
        self._lock = threading.RLock()

    def list_names(self) -> list[str]:
        with self._lock:
            return sorted(self._values)

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._values.get(str(name).upper())

    def put(self, name: str, value: str) -> None:
        with self._lock:
            self._values[str(name).upper()] = str(value)

    def delete(self, name: str) -> bool:
        with self._lock:
            return self._values.pop(str(name).upper(), None) is not None


# ---------------------------------------------------------------------------
# Redaction registry
# ---------------------------------------------------------------------------
class _Registered:
    __slots__ = ("handle", "name", "buffer", "replacement")

    def __init__(self, handle: str, name: str, buffer: Any) -> None:
        self.handle = handle
        self.name = name
        self.buffer = buffer
        self.replacement = "{{secret:" + name + "}}"

    def reveal(self) -> str:
        try:
            return self.buffer.reveal()
        except (ValueError, AttributeError):
            return ""


def _secret_buffer_cls() -> Any:
    # Imported lazily: the credentials package pulls the connector lifecycle in,
    # and the vault should stay importable in a bare unit lane.
    from atlas.credentials.secrets import SecretBuffer

    return SecretBuffer


# ---------------------------------------------------------------------------
# Vault
# ---------------------------------------------------------------------------
class Vault:
    """Login items bound to exact origins, filled without exposing plaintext."""

    def __init__(self, *, store: VaultStore | None = None) -> None:
        self._store: VaultStore = store if store is not None else AtlasSecretsStore()
        self._registered: list[_Registered] = []
        self._lock = threading.RLock()

    # -- listing -----------------------------------------------------------
    @staticmethod
    def secret_name(handle: str, field: str) -> str:
        """The exact secret name for one field of one login handle."""
        clean = str(handle or "").strip().upper()
        return f"{NAME_PREFIX}{clean}.{str(field).strip().upper()}"

    def list_items(self) -> list[dict[str, Any]]:
        """Handles + metadata only.  A password is never read or returned here."""
        try:
            grouped = self._grouped_names()
        except Exception as exc:  # noqa: BLE001 - a list failure stays diagnosable
            log.debug("vault.list_names_failed", extra={"error_type": type(exc).__name__})
            return []
        items: list[dict[str, Any]] = []
        for handle in sorted(grouped):
            fields = grouped[handle]
            if "password" not in fields:
                continue  # no credential -> nothing to fill
            username = self._get(fields.get("username", "")) or ""
            origin = normalize_origin(self._get(fields.get("origin", "")))
            label = self._get(fields.get("label", "")) or handle
            items.append(
                {
                    "handle": handle,
                    "label": label,
                    "origin": origin,
                    "kind": KIND_LOGIN,
                    "has_username": bool(username),
                    # The identifier is deliberately visible: it is not a secret.
                    "username": username,
                }
            )
        return items

    def _grouped_names(self) -> dict[str, dict[str, str]]:
        grouped: dict[str, dict[str, str]] = {}
        for raw in self._store.list_names():
            name = str(raw or "").strip().upper()
            if not name.startswith(NAME_PREFIX):
                continue
            parts = name.split(".")
            if len(parts) != 4:
                continue
            handle, field = parts[2], parts[3].lower()
            if field not in FIELDS or not _HANDLE_RE.fullmatch(handle):
                continue
            grouped.setdefault(handle, {})[field] = name
        return grouped

    def _get(self, name: str) -> str | None:
        if not name:
            return None
        try:
            value = self._store.get(name)
        except Exception as exc:  # noqa: BLE001 - a read failure is a missing value
            log.debug("vault.store_get_failed", extra={"error_type": type(exc).__name__})
            return None
        return str(value) if value is not None else None

    # -- fill --------------------------------------------------------------
    def fill(self, backend: VaultPageBackend, handle: str) -> dict[str, Any]:
        """Synchronous fill; returns only
        ``{success, kind, origin, filled_fields, identifier_filled}``.

        A failure returns ``{success: False, code, error}`` with fixed text.  No
        branch puts a credential into the returned value.

        The path is genuinely synchronous: Playwright's sync API keeps an
        asyncio loop running in this thread, so ``asyncio.run`` is never used
        here.  An async backend (a coroutine-returning ``evaluate``) is refused
        with ``VAULT_ASYNC_REQUIRED``; use :meth:`fill_async` from a loop.
        """
        try:
            return self._fill_sync(backend, handle)
        except VaultError as exc:
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - the tool boundary is total
            log.debug("vault.fill.unexpected", extra={"error_type": type(exc).__name__})
            return VaultError("VAULT_FILL_FAILED").to_dict()

    def _fill_sync(self, backend: VaultPageBackend, handle: str) -> dict[str, Any]:
        handle_text, fields, bound_origin = self._metadata(handle)
        if not _has_evaluate(backend):
            raise VaultError("VAULT_BACKEND_UNAVAILABLE")
        current_origin = backend_origin_sync(backend)
        if not current_origin:
            raise VaultError("VAULT_ORIGIN_UNKNOWN")
        if current_origin != bound_origin:
            raise VaultError("VAULT_ORIGIN_MISMATCH")
        buffer, username = self._resolve_login(fields)
        nonce = secrets.token_hex(8)
        registered = False
        try:
            argument = self._argument(buffer, bound_origin, username, nonce)
            try:
                raw = self._evaluate_sync(backend, argument)
            finally:
                argument["password"] = ""
                del argument
            filled = self._interpret(raw, nonce)
            self._register(handle_text, fields["password"], buffer)
            registered = True
            return self._success(filled, bound_origin)
        finally:
            if not registered:
                buffer.zeroize()

    async def fill_async(self, backend: VaultPageBackend, handle: str) -> dict[str, Any]:
        """Async fill for a coroutine-returning page backend."""
        handle_text, fields, bound_origin = self._metadata(handle)
        if not _has_evaluate(backend):
            raise VaultError("VAULT_BACKEND_UNAVAILABLE")
        current_origin = await backend_origin(backend)
        if not current_origin:
            raise VaultError("VAULT_ORIGIN_UNKNOWN")
        if current_origin != bound_origin:
            raise VaultError("VAULT_ORIGIN_MISMATCH")
        buffer, username = self._resolve_login(fields)
        nonce = secrets.token_hex(8)
        registered = False
        try:
            argument = self._argument(buffer, bound_origin, username, nonce)
            try:
                raw = await self._evaluate_async(backend, argument)
            finally:
                argument["password"] = ""
                del argument
            filled = self._interpret(raw, nonce)
            self._register(handle_text, fields["password"], buffer)
            registered = True
            return self._success(filled, bound_origin)
        finally:
            if not registered:
                buffer.zeroize()

    # -- fill helpers ------------------------------------------------------
    def _metadata(self, handle: str) -> tuple[str, dict[str, str], str]:
        """Handle/field names/bound origin; refuses before any password is read."""
        handle_text = str(handle or "").strip().upper()
        if not handle_text or not _HANDLE_RE.fullmatch(handle_text):
            raise VaultError("VAULT_ITEM_UNKNOWN")
        try:
            fields = self._grouped_names().get(handle_text) or {}
        except Exception as exc:  # noqa: BLE001 - store failure is a typed refusal
            log.debug("vault.fill.list_names_failed", extra={"error_type": type(exc).__name__})
            raise VaultError("VAULT_LIST_FAILED") from None
        if not fields.get("password"):
            raise VaultError("VAULT_ITEM_UNKNOWN")
        bound_origin = normalize_origin(self._get(fields.get("origin", "")))
        if not bound_origin:
            raise VaultError("VAULT_ORIGIN_UNKNOWN")
        return handle_text, fields, bound_origin

    def _resolve_login(self, fields: Mapping[str, str]) -> tuple[Any, str]:
        password = self._get(fields.get("password", ""))
        if not password:
            raise VaultError("VAULT_SECRET_MISSING")
        username = self._get(fields.get("username", "")) or ""
        buffer = _secret_buffer_cls()(password)
        del password
        return buffer, username

    @staticmethod
    def _argument(
        buffer: Any, bound_origin: str, username: str, nonce: str
    ) -> dict[str, Any]:
        return {
            "nonce": nonce,
            "origin": bound_origin,
            "username": username,
            "password": buffer.reveal(),
            "want_identifier": bool(username),
        }

    def _interpret(self, raw: Any, nonce: str) -> list[str]:
        """Validate the page answer; anything unexpected is a fixed refusal."""
        parsed = raw if isinstance(raw, Mapping) else None
        if parsed is None:
            raise VaultError("VAULT_FILL_FAILED")
        answered_nonce = str(parsed.get("nonce") or "")
        if answered_nonce and answered_nonce != nonce:
            raise VaultError("VAULT_FILL_FAILED")
        refused = str(parsed.get("refused") or "")
        if refused == "origin_changed":
            raise VaultError("VAULT_ORIGIN_CHANGED")
        if refused == "password_field_ambiguous":
            raise VaultError("VAULT_NO_PASSWORD_FIELD")
        if parsed.get("vault_failed"):
            raise VaultError("VAULT_FILL_FAILED")
        filled_raw = parsed.get("filled")
        filled = (
            [str(item) for item in filled_raw if str(item) in _FILLED_FIELDS]
            if isinstance(filled_raw, (list, tuple))
            else []
        )
        if "password" not in filled:
            raise VaultError("VAULT_NO_PASSWORD_FIELD")
        return filled

    @staticmethod
    def _success(filled: Sequence[str], bound_origin: str) -> dict[str, Any]:
        return {
            "success": True,
            "kind": KIND_LOGIN,
            "origin": bound_origin,
            "filled_fields": list(filled),
            "identifier_filled": "username" in filled,
        }

    def _evaluate_sync(self, backend: Any, argument: Mapping[str, Any]) -> Any:
        try:
            value = backend.evaluate(build_fill_script(), dict(argument))
        except Exception as exc:  # noqa: BLE001 - fixed failure, no backend text
            log.debug("vault.fill.evaluate_raised", extra={"error_type": type(exc).__name__})
            raise VaultError("VAULT_FILL_FAILED") from None
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise VaultError("VAULT_ASYNC_REQUIRED")
        return value

    async def _evaluate_async(self, backend: Any, argument: Mapping[str, Any]) -> Any:
        try:
            value = backend.evaluate(build_fill_script(), dict(argument))
            if inspect.isawaitable(value):
                value = await value
        except VaultError:
            raise
        except Exception as exc:  # noqa: BLE001 - fixed failure, no backend text
            log.debug("vault.fill.evaluate_raised", extra={"error_type": type(exc).__name__})
            raise VaultError("VAULT_FILL_FAILED") from None
        return value

    # -- redaction boundary -----------------------------------------------
    def register_secret(
        self, value: str, *, name: str = "", handle: str = ""
    ) -> None:
        """Register exact credential bytes with the redaction boundary.

        Used by :meth:`fill` after a successful write and available to callers
        that receive a credential from another local source (a masked prompt,
        a supervisor dialog).  The value is copied into a zeroizable buffer; the
        replacement is the usual ``{{secret:NAME}}`` handle.
        """
        text = str(value or "")
        if not text:
            return
        handle_text = str(handle or "").strip().upper()
        secret_name = str(name or "").strip().upper()
        if not secret_name:
            secret_name = (
                f"{NAME_PREFIX}{handle_text}.PASSWORD"
                if handle_text
                else f"{NAME_PREFIX}UNSCOPED.PASSWORD"
            )
        self._register(handle_text, secret_name, _secret_buffer_cls()(text))

    def _register(self, handle: str, name: str, buffer: Any) -> None:
        with self._lock:
            for index, existing in enumerate(self._registered):
                if existing.name == name:
                    existing.buffer.zeroize()
                    self._registered[index] = _Registered(handle, name, buffer)
                    return
            self._registered.append(_Registered(handle, name, buffer))

    def _revealed(self) -> list[tuple[str, str]]:
        with self._lock:
            return [
                (item.reveal(), item.replacement)
                for item in self._registered
                if not getattr(item.buffer, "zeroized", False)
            ]

    def contains_secret(self, text: object) -> bool:
        """True when ``text`` embeds any registered credential (comparison only)."""
        probe = str(text or "")
        if not probe:
            return False
        return any(secret and secret in probe for secret, _ in self._revealed())

    def scrub(self, value: Any) -> Any:
        """Replace registered credentials anywhere in a JSON-shaped value."""
        if isinstance(value, Mapping):
            return {self._scrub_text(str(key)): self.scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.scrub(item) for item in value]
        if isinstance(value, str):
            return self._scrub_text(value)
        return value

    def scrub_result(self, result: Mapping[str, Any]) -> dict[str, Any]:
        """Scrub a tool/result dict (the shape a later tool layer returns)."""
        return dict(self.scrub(result))

    def _scrub_text(self, text: str) -> str:
        if not text:
            return text
        out = text
        for secret, replacement in self._revealed():
            # A one- or two-character value would redact ordinary prose; the
            # same floor as atlas.secrets_store.redact.
            if len(secret) >= 3 and secret in out:
                out = out.replace(secret, replacement)
        return out

    def assert_no_plaintext(self, value: Any, *, where: str = "vault result") -> None:
        """Raise ``ValueError`` when ``value`` embeds a registered credential.

        The test/audit counterpart of :meth:`scrub`: it proves a serialised
        result (or a whole result tree) carries no plaintext.
        """
        from atlas.credentials.secrets import assert_no_plaintext as _assert

        for secret, _replacement in self._revealed():
            if secret:
                _assert(value, secret, where=where)

    # -- lifecycle ---------------------------------------------------------
    def forget(self, handle: str | None = None) -> int:
        """Drop (and zeroize) registered secrets for one handle, or all."""
        target = str(handle or "").strip().upper()
        removed = 0
        with self._lock:
            keep: list[_Registered] = []
            for item in self._registered:
                if handle is None or item.handle == target:
                    item.buffer.zeroize()
                    removed += 1
                else:
                    keep.append(item)
            self._registered = keep
        return removed

    def zeroize(self) -> None:
        """Erase every registered credential buffer."""
        self.forget(None)

    def describe(self) -> dict[str, Any]:
        """Non-secret status for logs/diagnostics."""
        with self._lock:
            count = len(self._registered)
            zeroized = bool(self._registered) and all(
                getattr(item.buffer, "zeroized", False) for item in self._registered
            )
        items = self.list_items()
        return {
            "store": type(self._store).__name__,
            "items": len(items),
            "handles": [item["handle"] for item in items],
            "registered_secrets": count,
            "zeroized": zeroized,
        }


__all__ = [
    "FIELDS",
    "FILL_SCRIPT",
    "KIND_LOGIN",
    "NAME_PREFIX",
    "AtlasSecretsStore",
    "MappingVaultStore",
    "ObjectPageBackend",
    "PlaywrightPageBackend",
    "Vault",
    "VaultError",
    "VaultPageBackend",
    "VaultStore",
    "backend_origin",
    "backend_origin_sync",
    "build_fill_script",
    "normalize_origin",
]
