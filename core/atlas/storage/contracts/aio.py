"""The awaitable form of the store's synchronous verbs.

``await store.aio.<repository>.<verb>(...)`` runs the same plain verb in a worker thread
through ``asyncio.to_thread`` and hands back its result or exception. The synchronous
``SessionDB`` boundary is single-writer and thread-safe for reads, so offloading the call
keeps the event loop responsive without introducing a second execution model: there is one
implementation of every verb, and ``aio`` is only a facade over it.
"""

from __future__ import annotations

import asyncio
import functools
from typing import Any, Callable

__all__ = ["AwaitableRepository", "AwaitableStore"]

#: Marks an object as one repository adapter, so ``aio`` wraps it instead of calling it.
REPOSITORY_MARKER = "_atlas_store_repository"


class AwaitableRepository:
    """The awaitable form of one repository: each public verb runs the plain verb in a thread."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)
        verb = getattr(self._repository, name)
        if not callable(verb):
            raise AttributeError(name)

        @functools.wraps(verb)
        async def awaitable(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(verb, *args, **kwargs)

        return awaitable


class AwaitableStore:
    """The ``aio`` view of a store handle: ``store.aio.<repository>`` is that repository's awaitable form."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        target = getattr(self._store, name)
        if getattr(target, REPOSITORY_MARKER, False):
            return AwaitableRepository(target)
        if callable(target):
            @functools.wraps(target)
            async def awaitable(*args: Any, **kwargs: Any) -> Any:
                return await asyncio.to_thread(target, *args, **kwargs)

            return awaitable
        return target