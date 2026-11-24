"""Per-server MCP account bindings and credential isolation.

The manager consults an :class:`McpAccountRegistry` at connection time.  A
binding is a durable ``grant`` record (metadata only) plus an ``api-key``
record (the account's provider environment) in
:class:`atlas.models.credential_store.LocalCredentialStore`.  The registry never
returns a record's plaintext through its display surface, never includes a
secret in an exception, and never mixes two owner contexts: records are keyed by
a digest over ``(context, server, account)`` and every read re-checks the
context carried by the binding record.

Switching accounts (:meth:`McpAccountRegistry.bind`) only changes which
credential record the server resolves; the previous account's record remains
available for switching back, but is never merged into the active environment.
Revocation (:meth:`McpAccountRegistry.revoke`) removes the binding plus that
account's credential record.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from atlas.models.credential_grammar import (
    credential_key,
    credential_ref,
    normalize_api_key,
)
from atlas.models.credential_store import ApiKeyRecord, GrantRecord, mask_credential

from .manager_errors import McpAccountError, McpCredentialError

__all__ = [
    "CredentialRecordStore",
    "McpAccountBinding",
    "McpAccountRegistry",
    "expand_credentials",
]


@runtime_checkable
class CredentialRecordStore(Protocol):
    """The record half of a credential store (``LocalCredentialStore`` satisfies it).

    ``modify_record`` receives a synchronous callback that returns the record to
    persist; the callback runs under the store's own locks.  ``list_records``
    returns entries exposing ``key`` and ``kind``.
    """

    def read_record(self, key: str) -> Any | None: ...

    def modify_record(
        self,
        key: str,
        mutate: Callable[[Any | None], Any | None],
    ) -> Any | None: ...

    def delete_record(self, key: str) -> None: ...

    def list_records(self) -> list[Any]: ...


@dataclass(frozen=True)
class McpAccountBinding:
    """One active account for one server in one owner context.

    ``credential_key`` and ``binding_key`` address records in the credential
    document; neither is secret.  The plaintext values live only in the store
    and in the resolved connection environment.
    """

    server: str
    account: str
    context: str
    credential_key: str
    binding_key: str
    profile: str | None = None
    workspace: str | None = None
    label: str = ""
    api_key_env: str | None = None
    api_key_header: str | None = None
    created_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe metadata; no credential plaintext is reachable from here."""
        return {
            "server": self.server,
            "account": self.account,
            "context": self.context,
            "credential_key": self.credential_key,
            "binding_key": self.binding_key,
            "profile": self.profile,
            "workspace": self.workspace,
            "label": self.label,
            "api_key_env": self.api_key_env,
            "api_key_header": self.api_key_header,
            "created_at": self.created_at,
        }


_CREDENTIAL_TEMPLATE = re.compile(r"\$\{credential:([A-Za-z_][A-Za-z0-9_]*)\}")
_HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")
_ACCOUNT_MAX_LENGTH = 128


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


def _plain(value: Any) -> str | None:
    """Accept ``str`` or ``ResolvedCredential`` and return only the value."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    resolved = getattr(value, "value", None)
    return resolved if isinstance(resolved, str) else None


def expand_credentials(
    values: Mapping[str, str] | None,
    resolver: Callable[[str], Any] | None,
    *,
    strict: bool = True,
) -> tuple[dict[str, str], frozenset[str]]:
    """Expand ``${credential:NAME}`` tokens in an env/header mapping.

    Returns the expanded mapping and the resolved plaintext values so the
    caller can scrub them from diagnostics.  With ``strict=True`` an
    unconfigured reference is a :class:`McpCredentialError` instead of a
    template string being handed to a child process or an HTTP header.
    """
    expanded: dict[str, str] = {}
    secrets: set[str] = set()
    for name, raw in dict(values or {}).items():
        if not isinstance(name, str) or not isinstance(raw, str):
            raise McpCredentialError(
                "MCP environment and header values must be strings",
                field=str(name),
                reason="not_a_string",
            )

        def replace(match: re.Match[str]) -> str:
            ref = match.group(1)
            if resolver is None:
                resolved = None
            else:
                resolved = _plain(resolver(ref))
            if resolved is None:
                if strict:
                    raise McpCredentialError(
                        f'credential reference "{ref}" is not configured',
                        reference=ref,
                        field=name,
                    )
                return ""
            secrets.add(resolved)
            return resolved

        value = _CREDENTIAL_TEMPLATE.sub(replace, raw)
        if "${credential:" in value:
            raise McpCredentialError(
                f'field "{name}" contains a malformed ${{credential:...}} token',
                field=name,
                reason="malformed_template",
            )
        expanded[name] = value
    return expanded, frozenset(secrets)


class McpAccountRegistry:
    """Account bindings for one owner context over one credential document.

    ``context`` is the manager's owner-context key; records belonging to a
    different context are ignored even when the document is shared.  ``scope``
    is the credential-key scope (default ``"mcp"``), validated by
    :func:`atlas.models.credential_grammar.credential_key`.
    """

    def __init__(
        self,
        store: CredentialRecordStore,
        *,
        context: str = "default",
        scope: str = "mcp",
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(context, str) or not context:
            raise McpAccountError("account context must be a non-empty string", reason="context")
        # Validates the scope segment without writing anything.
        credential_key(scope, "acct-0")
        self._store = store
        self._context = context
        self._scope = scope
        self._clock = clock
        self._lock = threading.RLock()
        self._bindings: dict[str, McpAccountBinding] = {}
        self._loaded = False

    @property
    def context(self) -> str:
        return self._context

    @property
    def store(self) -> CredentialRecordStore:
        return self._store

    # ---- addressing -------------------------------------------------------

    def credential_key_for(self, server: str, account: str) -> str:
        """Deterministic credential record address for one (context, server, account)."""
        return credential_key(
            self._scope,
            f"acct-{_digest(self._context, str(server), str(account))}",
        )

    def binding_key_for(self, server: str, account: str) -> str:
        """Deterministic grant record address for one (context, server, account)."""
        return credential_key(
            self._scope,
            f"bind-{_digest(self._context, str(server), str(account))}",
        )

    # ---- validation -------------------------------------------------------

    @staticmethod
    def _require_text(value: Any, field_name: str, *, max_length: int = _ACCOUNT_MAX_LENGTH) -> str:
        if not isinstance(value, str) or not value.strip():
            raise McpAccountError(
                f"{field_name} must be a non-empty string",
                field=field_name,
            )
        if any(ord(char) < 0x20 for char in value):
            raise McpAccountError(
                f"{field_name} must not contain control characters",
                field=field_name,
            )
        if len(value) > max_length:
            raise McpAccountError(
                f"{field_name} is longer than {max_length} characters",
                field=field_name,
            )
        return value.strip()

    @staticmethod
    def _require_env(env: Mapping[str, str] | None) -> dict[str, str]:
        if env is None:
            return {}
        if not isinstance(env, Mapping):
            raise McpAccountError("env must be a mapping", field="env")
        parsed: dict[str, str] = {}
        for name, value in env.items():
            if not isinstance(name, str):
                raise McpAccountError("env names must be strings", field="env")
            try:
                credential_ref(name)
            except TypeError as exc:
                raise McpAccountError(
                    "env names must be POSIX references",
                    field="env",
                    name=name,
                ) from exc
            if not isinstance(value, str) or not value:
                raise McpAccountError(
                    "env values must be non-empty strings",
                    field="env",
                    name=name,
                )
            parsed[name] = value
        return parsed

    # ---- persistence ------------------------------------------------------

    def _record(self, binding: McpAccountBinding) -> GrantRecord:
        return GrantRecord(payload=binding.as_dict())

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        bindings: dict[str, McpAccountBinding] = {}
        for entry in self._store.list_records():
            key = getattr(entry, "key", None)
            kind = getattr(entry, "kind", None)
            if not isinstance(key, str) or kind != "grant":
                continue
            if not key.startswith(f"{self._scope}/bind-"):
                continue
            record = self._store.read_record(key)
            payload = getattr(record, "payload", None)
            if not isinstance(payload, Mapping):
                continue
            if payload.get("context") != self._context:
                continue
            try:
                binding = McpAccountBinding(
                    server=str(payload["server"]),
                    account=str(payload["account"]),
                    context=str(payload["context"]),
                    credential_key=str(payload["credential_key"]),
                    binding_key=key,
                    profile=payload.get("profile"),
                    workspace=payload.get("workspace"),
                    label=str(payload.get("label") or ""),
                    api_key_env=payload.get("api_key_env"),
                    api_key_header=payload.get("api_key_header"),
                    created_at=float(payload.get("created_at") or 0.0),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise McpAccountError(
                    "stored account binding is malformed",
                    scope=self._scope,
                    binding_key=key,
                ) from exc
            if (
                not binding.server
                or not binding.account
                or binding.credential_key
                != self.credential_key_for(binding.server, binding.account)
                or binding.binding_key != key
            ):
                raise McpAccountError(
                    "stored account binding points outside its owner context",
                    scope=self._scope,
                    binding_key=key,
                )
            previous = bindings.get(binding.server)
            if previous is None or previous.created_at <= binding.created_at:
                bindings[binding.server] = binding
        self._bindings = bindings

    def refresh(self) -> None:
        """Drop the cached binding index and re-read the credential document."""
        with self._lock:
            self._loaded = False
            self._load_locked()

    # ---- bindings ---------------------------------------------------------

    def bind(
        self,
        server: str,
        account: str,
        *,
        env: Mapping[str, str] | None = None,
        api_key: str | None = None,
        api_key_env: str | None = None,
        api_key_header: str | None = None,
        label: str = "",
        profile: str | None = None,
        workspace: str | None = None,
    ) -> McpAccountBinding:
        """Bind (or switch to) one account for a server.

        The account's provider environment is written to a single ``api-key``
        record; a binding over a different account leaves the previous account's
        record untouched but removes its binding row, so only the selected set
        is ever resolved for the server.
        """
        server = self._require_text(server, "server")
        account = self._require_text(account, "account")
        parsed_env = self._require_env(env)
        if api_key is not None:
            if not isinstance(api_key, str) or not api_key or not api_key.strip():
                raise McpAccountError("api_key must be a non-empty string", field="api_key")
            if any(ord(char) < 0x20 or ord(char) == 0x7F for char in api_key):
                raise McpAccountError(
                    "api_key must not contain control characters", field="api_key"
                )
            if api_key_env and not api_key_header:
                verdict = normalize_api_key(api_key)
                if not verdict.ok:
                    raise McpAccountError(f"api_key is invalid: {verdict.reason}", field="api_key")
                api_key = verdict.value
            if not api_key_env and not api_key_header:
                raise McpAccountError(
                    "api_key_env or api_key_header is required when api_key is supplied",
                    field="api_key_env",
                )
        if api_key_header is not None:
            if not isinstance(api_key_header, str) or not _HEADER_NAME_PATTERN.fullmatch(
                api_key_header
            ):
                raise McpAccountError(
                    "api_key_header must be a valid HTTP header name",
                    field="api_key_header",
                )
            if not api_key:
                raise McpAccountError(
                    "api_key is required when api_key_header is supplied",
                    field="api_key_header",
                )
        if api_key_env is not None:
            try:
                credential_ref(api_key_env)
            except TypeError as exc:
                raise McpAccountError(
                    "api_key_env must be a POSIX reference",
                    field="api_key_env",
                ) from exc
        if label and (not isinstance(label, str) or any(ord(c) < 0x20 for c in label)):
            raise McpAccountError("label must be a single-line string", field="label")
        for field_name, value in (("profile", profile), ("workspace", workspace)):
            if value is not None and (
                not isinstance(value, str) or not value.strip() or any(ord(c) < 0x20 for c in value)
            ):
                raise McpAccountError(
                    f"{field_name} must be a non-empty single-line string or None",
                    field=field_name,
                )

        credential = self.credential_key_for(server, account)
        binding_key = self.binding_key_for(server, account)
        binding = McpAccountBinding(
            server=server,
            account=account,
            context=self._context,
            credential_key=credential,
            binding_key=binding_key,
            profile=profile,
            workspace=workspace,
            label=label or "",
            api_key_env=api_key_env,
            api_key_header=api_key_header,
            created_at=float(self._clock()),
        )
        with self._lock:
            self._load_locked()
            previous = self._bindings.get(server)
            if parsed_env or api_key is not None:
                self._store.modify_record(
                    credential,
                    lambda _current: ApiKeyRecord(key=api_key, env=parsed_env or None),
                )
            else:
                # A binding without its own secrets is valid (ambient environment);
                # a stale record from an earlier bind of this same account is not.
                self._store.delete_record(credential)
            self._store.modify_record(binding_key, lambda _current: self._record(binding))
            if previous is not None and previous.binding_key != binding_key:
                self._store.delete_record(previous.binding_key)
            self._bindings[server] = binding
        return binding

    def switch(self, server: str, account: str, **kwargs: Any) -> McpAccountBinding:
        """Alias for :meth:`bind`; switching is a bind over the same server."""
        return self.bind(server, account, **kwargs)

    def active(self, server: str) -> McpAccountBinding | None:
        """The active binding for a server in this context, if any."""
        with self._lock:
            self._load_locked()
            return self._bindings.get(server)

    def list_bindings(self) -> list[McpAccountBinding]:
        with self._lock:
            self._load_locked()
            return sorted(self._bindings.values(), key=lambda item: item.server)

    def revoke(self, server: str, *, account: str | None = None) -> McpAccountBinding | None:
        """Remove a binding and its credential record.

        ``account`` selects a non-active account for credential cleanup; the
        active binding is removed only when it names that account (or when the
        caller omits ``account``).  Returns the removed binding, if any.
        """
        server = self._require_text(server, "server")
        if account is not None:
            account = self._require_text(account, "account")
        with self._lock:
            self._load_locked()
            active = self._bindings.get(server)
            target_account = account or (active.account if active else None)
            if target_account is None:
                return None
            self._store.delete_record(self.credential_key_for(server, target_account))
            if active is not None and active.account == target_account:
                self._store.delete_record(active.binding_key)
                self._bindings.pop(server, None)
                return active
        return None

    # ---- consumption ------------------------------------------------------

    def resolve_env(self, server: str, *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """Plaintext environment for the active account.

        A missing credential record is a structured refusal: silently connecting
        without the account's environment would run the server as the wrong
        identity.  No secret is quoted in the error.
        """
        binding = self.active(server)
        resolved: dict[str, str] = {}
        if binding is not None:
            record = self._store.read_record(binding.credential_key)
            if not isinstance(record, ApiKeyRecord):
                raise McpCredentialError(
                    f'server "{server}" has no credential record for its bound account',
                    server=server,
                    account=binding.account,
                )
            resolved.update(record.env or {})
            if record.key is not None:
                if binding.api_key_env:
                    resolved[binding.api_key_env] = record.key
                elif not binding.api_key_header:
                    raise McpCredentialError(
                        f'server "{server}" binds an api key without an '
                        "api_key_env or api_key_header name",
                        server=server,
                        account=binding.account,
                    )
        if extra:
            resolved.update({str(key): str(value) for key, value in extra.items()})
        return resolved

    def resolve_headers(self, server: str) -> dict[str, str]:
        """Plaintext HTTP header for the active account's API key.

        A binding that supplies ``api_key_header`` injects the record's key as
        the entire header value (put a scheme prefix such as ``"Bearer "`` in
        the stored key when the server expects one).  No value is ever returned
        for an account that has no key or no header name.
        """
        binding = self.active(server)
        if binding is None or not binding.api_key_header:
            return {}
        record = self._store.read_record(binding.credential_key)
        if not isinstance(record, ApiKeyRecord):
            raise McpCredentialError(
                f'server "{server}" has no credential record for its bound account',
                server=server,
                account=binding.account,
            )
        if record.key is None:
            return {}
        return {binding.api_key_header: record.key}

    def describe(self, server: str) -> dict[str, Any]:
        """Masked account display for status surfaces.

        Values pass through :func:`atlas.models.credential_store.mask_credential`;
        no plaintext is reachable from the returned mapping.
        """
        binding = self.active(server)
        if binding is None:
            return {"server": server, "bound": False, "context": self._context}
        record = self._store.read_record(binding.credential_key)
        configured = isinstance(record, ApiKeyRecord)
        env: dict[str, str] = {}
        api_key: str | None = None
        if configured:
            env = {name: mask_credential(value) for name, value in (record.env or {}).items()}
            api_key = mask_credential(record.key) if record.key is not None else None
        payload = binding.as_dict()
        payload.update(
            {
                "bound": True,
                "configured": configured,
                "env": env,
                "api_key": api_key,
            }
        )
        return payload

    def describe_all(self) -> list[dict[str, Any]]:
        return [self.describe(binding.server) for binding in self.list_bindings()]

    def resolve_reference(self, ref: str) -> str | None:
        """Resolve a global credential reference through the same document."""
        try:
            credential_ref(ref)
        except TypeError as exc:
            raise McpCredentialError(
                f'invalid credential reference "{ref}"',
                reference=ref,
            ) from exc
        resolver = getattr(self._store, "resolve", None)
        if not callable(resolver):
            return None
        return _plain(resolver(ref))
