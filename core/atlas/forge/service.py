"""One forge service: provider registry + in-memory review queues + AutoReview entry.

The router and any future caller use this service; providers are never dispatched
through a second registry. Configuration only registers providers; it never performs
network I/O at construction time.
"""
from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from typing import Any

from atlas.forge.auto_review import AutoReviewEngine, AutoReviewResult
from atlas.forge.errors import ForgeError, ForgeErrorCode
from atlas.forge.github import GitHubProvider
from atlas.forge.gitlab import GitLabProvider
from atlas.forge.models import ChangeRequestRef, ForgeLineComment, ReviewEvent
from atlas.forge.provider import ForgeProvider, ForgeRegistry
from atlas.forge.queue import ReviewQueue


class ForgeService:
    """Provider lookup plus per-process queue lifecycle."""

    def __init__(self, registry: ForgeRegistry | None = None) -> None:
        self.registry = registry or ForgeRegistry()
        self._lock = threading.RLock()
        self._queues: dict[str, ReviewQueue] = {}

    @classmethod
    def from_config(cls, config: Any = None) -> ForgeService:
        """Build providers from an optional ``[forge.*]`` config section.

        A section needs an explicit ``base_url`` (or ``enabled=true`` with the default
        host URL). No section means no provider and the router answers 503; the service
        never invents credentials or contacts a host on its own.
        """
        service = cls()
        try:
            source = config if config is not None else _load_config()
            section = source.get("forge", {}) if hasattr(source, "get") else {}
        except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
            return service
        if not isinstance(section, Mapping):
            return service
        for name, factory, default_url in (
            ("github", GitHubProvider, "https://api.github.com"),
            ("gitlab", GitLabProvider, "https://gitlab.com/api/v4"),
        ):
            raw = section.get(name)
            if not isinstance(raw, Mapping):
                continue
            if raw.get("enabled") is False:
                continue
            base_url = str(raw.get("base_url") or "").strip()
            if not base_url and raw.get("enabled") is not True:
                continue
            token = str(raw.get("token") or "").strip() or None
            try:
                service.registry.register(factory(base_url=base_url or default_url, token=token))
            except (ForgeError, TypeError, ValueError):
                continue
        return service

    # ---------------------------------------------------------------- providers
    def provider_for(self, ref: ChangeRequestRef) -> ForgeProvider:
        return self.registry.require(ref.repository.forge)

    def ensure_host(self, provider: ForgeProvider, ref: ChangeRequestRef) -> None:
        if ref.repository.host.lower() not in {host.lower() for host in provider.hosts}:
            raise ForgeError(
                ForgeErrorCode.UNSUPPORTED,
                f"{provider.forge} provider does not serve host {ref.repository.host}",
                details={"host": ref.repository.host, "served": list(provider.hosts)},
            )

    def providers(self) -> tuple[ForgeProvider, ...]:
        return self.registry.providers()

    # ------------------------------------------------------------------- queues
    def create_queue(
        self,
        ref: ChangeRequestRef,
        *,
        head_sha: str = "",
        comments: Iterable[ForgeLineComment] = (),
        summary: str = "",
        event: ReviewEvent | str = ReviewEvent.COMMENT,
    ) -> ReviewQueue:
        provider = self.provider_for(ref)
        self.ensure_host(provider, ref)
        snapshot = provider.fetch(ref)
        requested = str(head_sha or "").strip()
        if requested and requested.lower() != snapshot.head_sha.lower():
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                "queued head does not match the current change request head",
                details={"requested_head_sha": requested, "actual_head_sha": snapshot.head_sha},
            )
        queue = ReviewQueue(
            provider=provider,
            ref=ref,
            head_sha=snapshot.head_sha,
            base_sha=snapshot.base_sha,
            summary=str(summary or ""),
            event=ReviewEvent.parse(event),
        )
        values = list(comments)
        if values:
            queue.add_comments(values)
        with self._lock:
            self._queues[queue.queue_id] = queue
        return queue

    def remember_queue(self, queue: ReviewQueue) -> ReviewQueue:
        with self._lock:
            self._queues[queue.queue_id] = queue
        return queue

    def get_queue(self, queue_id: str) -> ReviewQueue:
        with self._lock:
            queue = self._queues.get(str(queue_id or "").strip())
        if queue is None:
            raise ForgeError(
                ForgeErrorCode.NOT_FOUND,
                f"unknown review queue: {queue_id}",
                details={"queue_id": str(queue_id or "")},
            )
        return queue

    def discard_queue(self, queue_id: str) -> dict[str, Any]:
        return self.get_queue(queue_id).discard()

    def list_queues(self) -> list[dict[str, Any]]:
        with self._lock:
            queues = list(self._queues.values())
        return [queue.snapshot() for queue in queues]

    # ---------------------------------------------------------------- auto review
    def auto_review(self, ref: ChangeRequestRef, **options: Any) -> AutoReviewResult:
        provider = self.provider_for(ref)
        self.ensure_host(provider, ref)
        result = AutoReviewEngine(provider).review(ref, **options)
        if result.queue is not None:
            self.remember_queue(result.queue)
        return result


_DEFAULT_SERVICE: ForgeService | None = None
_DEFAULT_LOCK = threading.RLock()


def _load_config() -> Any:
    from atlas.config import get_config

    return get_config()


def default_forge_service() -> ForgeService:
    """Process-wide lazily configured service used when the app sets no instance."""
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = ForgeService.from_config()
        return _DEFAULT_SERVICE


def set_default_forge_service(service: ForgeService | None) -> None:
    """Replace the lazy default; tests and the integration commit can pin one instance."""
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        _DEFAULT_SERVICE = service
