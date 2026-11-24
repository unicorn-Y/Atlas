"""The single ForgeProvider contract and provider registry.

GitHub and GitLab adapters subclass :class:`BaseForgeProvider`; every caller (the
review queue, AutoReview and the ``/api/forge`` router) goes through this one surface.
There is deliberately no second dispatch path in the package.
"""
from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

from atlas.forge.errors import ForgeError, ForgeErrorCode, error_from_http
from atlas.forge.models import (
    ChangeRequestRef,
    ChangeRequestSnapshot,
    PublicationReceipt,
    PublishRequest,
)
from atlas.forge.transport import HttpResponse, HttpTransport, StandardHttpTransport


class ForgeProvider(ABC):
    """Host-specific access to one forge family and its change requests."""

    forge: str = ""
    hosts: tuple[str, ...] = ()
    label: str = ""
    change_request_noun: str = "change-request"

    @abstractmethod
    def fetch(self, ref: ChangeRequestRef) -> ChangeRequestSnapshot:
        """Read the current metadata of one change request."""

    @abstractmethod
    def diff(self, ref: ChangeRequestRef, *, head_sha: str | None = None) -> str:
        """Read the unified diff, refusing a stale head when ``head_sha`` is supplied."""

    @abstractmethod
    def publish_review(self, ref: ChangeRequestRef, request: PublishRequest) -> PublicationReceipt:
        """Publish one explicit batch review, after checking the head has not moved."""

    def revoke_draft(self, ref: ChangeRequestRef, draft_id: str) -> None:
        """Withdraw a remote draft created by this provider."""
        raise ForgeError(
            ForgeErrorCode.UNSUPPORTED,
            f"{self.label or self.forge} provider does not support withdrawing drafts",
        )

    @abstractmethod
    def change_request_url(self, ref: ChangeRequestRef) -> str:
        """Build the canonical web URL of one change request."""

    def describe(self) -> dict[str, Any]:
        return {
            "forge": self.forge,
            "hosts": list(self.hosts),
            "label": self.label,
            "change_request_noun": self.change_request_noun,
        }


class BaseForgeProvider(ForgeProvider):
    """Shared transport, authentication and HTTP error mapping for both adapters."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        base_url: str,
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.transport = transport or StandardHttpTransport(timeout=timeout)
        self.base_url = str(base_url or "").rstrip("/")
        if not self.base_url:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "forge base_url is required")
        self.token = str(token or "")
        self.timeout = float(timeout)

    def _auth_headers(self) -> dict[str, str]:
        return {}

    def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        headers: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | bytes | None = None,
        timeout: float | None = None,
        ok_statuses: tuple[int, ...] = (200, 201, 204),
    ) -> HttpResponse:
        url = f"{self.base_url}/{str(path).lstrip('/')}"
        request_headers = {**self._auth_headers(), **dict(headers or {})}
        payload: bytes | None
        if isinstance(body, (bytes, bytearray)):
            payload = bytes(body)
        elif body is None:
            payload = None
        else:
            import json

            payload = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        response = self.transport.request(
            method, url, headers=request_headers, body=payload, timeout=timeout,
        )
        if response.status not in ok_statuses:
            message = _host_message(response)
            raise error_from_http(
                response.status,
                operation,
                message=message,
                details={"provider": self.forge, "url": url},
            )
        return response

    def _ensure_host(self, ref: ChangeRequestRef) -> None:
        host = ref.repository.host.lower()
        if host not in {item.lower() for item in self.hosts}:
            raise ForgeError(
                ForgeErrorCode.UNSUPPORTED,
                f"{self.forge} provider does not serve host {ref.repository.host}",
                details={"host": ref.repository.host, "served": list(self.hosts)},
            )


def _host_message(response: HttpResponse) -> str | None:
    """Best-effort human message from a GitHub/GitLab error body."""
    try:
        payload = response.json()
    except ForgeError:
        text = response.text().strip()
        return text[:500] or None
    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("error")
        if isinstance(message, str) and message.strip():
            return message.strip()[:1000]
        errors = payload.get("errors")
        if errors is not None:
            return str(errors)[:1000]
    return None


class ForgeRegistry:
    """One provider per forge family and host, with no shadow dispatch order."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, ForgeProvider] = {}

    def register(self, provider: ForgeProvider) -> ForgeProvider:
        forge = str(provider.forge or "").strip().lower()
        if not forge:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "provider forge name is required")
        if not provider.hosts:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT,
                             f"provider {forge} must declare at least one host")
        with self._lock:
            existing = self._providers.get(forge)
            if existing is not None:
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    f"a provider for {forge} is already registered",
                    details={"forge": forge},
                )
            taken = {
                host.lower(): item.forge
                for item in self._providers.values()
                for host in item.hosts
            }
            for host in provider.hosts:
                owner = taken.get(str(host).lower())
                if owner is not None:
                    raise ForgeError(
                        ForgeErrorCode.CONFLICT,
                        f"host {host} is already served by the {owner} provider",
                        details={"host": host, "provider": owner},
                    )
            self._providers[forge] = provider
        return provider

    def get(self, forge: str) -> ForgeProvider | None:
        with self._lock:
            return self._providers.get(str(forge or "").strip().lower())

    def require(self, forge: str) -> ForgeProvider:
        provider = self.get(forge)
        if provider is None:
            raise ForgeError(
                ForgeErrorCode.NOT_CONFIGURED,
                f"no forge provider is registered for {forge!r}",
                details={"forge": f"{forge}", "configured": self.forges()},
            )
        return provider

    def providers(self) -> tuple[ForgeProvider, ...]:
        with self._lock:
            return tuple(self._providers.values())

    def forges(self) -> list[str]:
        with self._lock:
            return sorted(self._providers)
