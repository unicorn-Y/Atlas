"""Credential ownership for custom OpenAI-compatible model entries.

Ported behaviour from NousResearch/hermes-agent@663362680b6ffa4fbffeb58f6682564239a1953b
``agent/custom_entry_pool.py`` (MIT, (c) Nous Research): a custom endpoint's
key belongs to that entry alone. Atlas has no shared pool slug for custom
models (each custom model keeps its own ``base_url`` and its key in the OS
credential store under ``atlas:model:<id>``), so the semantics reduce to:

* register a custom model with **its own** ``base_url`` and key id;
* the secret is written straight to the injected credential store — never to
  settings, a file, a log or the entry object;
* :meth:`CustomEntryPool.select` matches the exact model and returns that
  entry only; it never consults a provider pool, never falls back to another
  model and never returns a provider key;
* :meth:`CustomEntryPool.route_for` makes the isolation explicit: a custom
  entry wins for its model, and a provider pool passed in is ignored for that
  model (``None`` when the model is not custom).

This module performs no HTTP and no refresh: custom keys are static.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

__all__ = ["CustomEntry", "CustomEntryPool"]

_SLUG = re.compile(r"[^a-z0-9_.-]+")


def _slug(value: str) -> str:
    return _SLUG.sub("-", str(value or "").strip().lower()).strip("-") or "custom"


def _validate_base_url(base_url: str) -> str:
    raw = str(base_url or "").strip().rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("custom entry base_url must be an absolute http(s) URL")
    return raw


@dataclass(frozen=True)
class CustomEntry:
    """One custom endpoint/model registration; holds a key *reference*, not a secret."""

    name: str
    model: str
    base_url: str
    key_id: str
    label: str = ""

    @property
    def account(self) -> str:
        return f"atlas.custom.{_slug(self.name)}.key.{_slug(self.key_id)}"

    def as_route(self) -> dict[str, Any]:
        """Routing facts a caller needs; no credential ever appears here."""
        return {
            "name": self.name,
            "model": self.model,
            "base_url": self.base_url,
            "key_id": self.key_id,
            "account": self.account,
        }


class CustomEntryPool:
    """Registry of custom model entries with entry-scoped credential selection."""

    def __init__(self, *, store: Any | None = None, account_prefix: str = "atlas.custom") -> None:
        self._store = store if store is not None else _default_store()
        self._account_prefix = str(account_prefix or "atlas.custom")
        self._entries: dict[str, CustomEntry] = {}
        self._by_name: dict[str, CustomEntry] = {}

    # -- registration -----------------------------------------------------
    def register(
        self,
        name: str | None = None,
        *,
        model: str,
        base_url: str,
        api_key: str | None = None,
        key_id: str | None = None,
        label: str = "",
    ) -> CustomEntry:
        """Register a custom model and (optionally) store its key.

        ``api_key`` is written to the credential store immediately and is never
        kept on the entry, returned, logged or written to settings. A second
        registration for an already-registered model under another name is
        refused so a provider/custom key can never be silently re-bound.
        """
        normalized_model = str(model or "").strip()
        if not normalized_model:
            raise ValueError("custom entry requires a model")
        entry_name = str(name or normalized_model).strip() or normalized_model
        if normalized_model in self._entries and self._entries[normalized_model].name != entry_name:
            raise ValueError(
                f"model {normalized_model!r} is already registered to "
                f"{self._entries[normalized_model].name!r}"
            )
        if entry_name in self._by_name and self._by_name[entry_name].model != normalized_model:
            raise ValueError(f"custom entry name {entry_name!r} is already registered")
        target = _validate_base_url(base_url)
        entry = CustomEntry(
            name=entry_name,
            model=normalized_model,
            base_url=target,
            key_id=_slug(key_id or f"{entry_name}-{normalized_model}"),
            label=str(label or ""),
        )
        if api_key:
            self._store.set(self._account(entry), str(api_key))
        self._entries[normalized_model] = entry
        self._by_name[entry_name] = entry
        return entry

    def _account(self, entry: CustomEntry) -> str:
        # Keep the configurable prefix so two profiles can share a keyring.
        return f"{self._account_prefix}.{_slug(entry.name)}.key.{_slug(entry.key_id)}"

    # -- selection --------------------------------------------------------
    def select(self, model: str) -> CustomEntry | None:
        """The entry registered for exactly ``model`` (never another model's key)."""
        return self._entries.get(str(model or "").strip())

    def route_for(self, model: str, *, provider_pool: Any | None = None) -> CustomEntry | None:
        """The custom entry that owns ``model``; ``provider_pool`` is never consulted.

        Explicit isolation seam: a caller that has both a provider pool and a
        custom registry calls this first. ``None`` means the model is not
        custom and the caller may use its provider route/pool instead.
        """
        del provider_pool  # documented: custom keys never mix with a provider pool
        return self.select(model)

    def api_key_for(self, entry: CustomEntry) -> str:
        """Read the entry's key from the credential store (``""`` when absent)."""
        try:
            return str(self._store.get(self._account(entry)) or "")
        except Exception:  # noqa: BLE001 - an unavailable store is simply "no key"
            return ""

    def entries(self) -> list[CustomEntry]:
        return list(self._entries.values())

    def unregister(self, model: str) -> CustomEntry | None:
        """Drop the registration (the stored key is left for the store owner)."""
        entry = self._entries.pop(str(model or "").strip(), None)
        if entry is not None:
            self._by_name.pop(entry.name, None)
        return entry

    def clear(self) -> None:
        self._entries.clear()
        self._by_name.clear()

    def __len__(self) -> int:
        return len(self._entries)


def _default_store() -> Any:
    """The OS credential store Atlas already uses for provider keys."""
    from atlas.telegram import KeyringCredentialStore

    return KeyringCredentialStore()