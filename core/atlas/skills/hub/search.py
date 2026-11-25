"""Unified parallel search across Skills Hub sources with dedupe, ranking and TTL cache."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from atlas.skills.hub.models import TRUST_RANK, HubError, HubSkill, SearchResult
from atlas.skills.hub.sources import HubSource


def canonical_skill_name(name: str) -> str:
    """Stable duplicate key: casefolded name with underscores mapped to hyphens."""
    return name.strip().casefold().replace("_", "-")


class HubSearchEngine:
    """Fan out to every source, merge duplicates and rank the result set."""

    def __init__(
        self,
        sources: Sequence[HubSource],
        *,
        cache: dict[Any, Any] | None = None,
        cache_ttl: float = 60.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.sources = tuple(sources)
        self.cache: dict[Any, Any] = cache if cache is not None else {}
        self.cache_ttl = float(cache_ttl)
        self.clock = clock
        self._priority = {source.name: index for index, source in enumerate(self.sources)}

    def _select(self, source: str | None) -> tuple[HubSource, ...]:
        if source is None:
            return self.sources
        wanted = [
            candidate for candidate in self.sources
            if candidate.name.casefold() == source.casefold()
        ]
        if not wanted:
            raise HubError(
                f"unknown skill source: {source}", code="unknown_source",
                details={"available": [candidate.name for candidate in self.sources]},
            )
        return tuple(wanted)

    def _priority_of(self, skill: HubSkill) -> int:
        return self._priority.get(skill.source, len(self.sources))

    def _better(self, candidate: HubSkill, current: HubSkill) -> bool:
        candidate_rank = TRUST_RANK.get(candidate.trust_level, 0)
        current_rank = TRUST_RANK.get(current.trust_level, 0)
        if candidate_rank != current_rank:
            return candidate_rank > current_rank
        candidate_priority = self._priority_of(candidate)
        current_priority = self._priority_of(current)
        if candidate_priority != current_priority:
            return candidate_priority < current_priority
        return (candidate.name.casefold(), candidate.id) < (
            current.name.casefold(), current.id
        )

    def _bucket(self, skill: HubSkill, query: str) -> int:
        if not query:
            return 0
        lowered = query.casefold()
        canonical = canonical_skill_name(skill.name)
        if skill.name.casefold() == lowered or canonical == lowered:
            return 0
        if skill.name.casefold().startswith(lowered) or canonical.startswith(lowered):
            return 1
        haystack = " ".join((
            skill.name, skill.description, skill.id, " ".join(skill.tags),
        )).casefold()
        return 2 if lowered in haystack else 3

    def _merge(
        self, results: list[tuple[HubSource, list[HubSkill]]], query: str
    ) -> list[HubSkill]:
        winners: dict[str, HubSkill] = {}
        alternates: dict[str, list[HubSkill]] = {}
        seen: set[tuple[str, str]] = set()
        for source, items in results:
            for item in items:
                if not isinstance(item, HubSkill):
                    continue
                key = (source.name, item.id)
                if key in seen:
                    continue
                seen.add(key)
                canonical = canonical_skill_name(item.name)
                if not canonical:
                    continue
                current = winners.get(canonical)
                if current is None:
                    winners[canonical] = item
                    continue
                if self._better(item, current):
                    winners[canonical] = item
                    alternates.setdefault(canonical, []).insert(0, current)
                else:
                    alternates.setdefault(canonical, []).append(item)
        merged: list[HubSkill] = []
        for canonical, skill in winners.items():
            items = alternates.get(canonical)
            if not items:
                merged.append(skill)
                continue
            ordered = sorted(
                items, key=lambda item: (item.source.casefold(), item.name.casefold(), item.id)
            )
            merged.append(replace(skill, raw={
                **skill.raw,
                "alternates": [alternate.to_dict() for alternate in ordered],
            }))
        merged.sort(key=lambda skill: (
            self._bucket(skill, query),
            -TRUST_RANK.get(skill.trust_level, 0),
            self._priority_of(skill),
            canonical_skill_name(skill.name),
            skill.name.casefold(),
            skill.id,
        ))
        return merged

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        source: str | None = None,
    ) -> SearchResult:
        normalized_query = query.strip()
        effective_limit = max(1, int(limit))
        cache_key = (normalized_query.casefold(), source or "")
        cached = self.cache.get(cache_key)
        now = self.clock()
        if cached is not None:
            timestamp, cached_limit, cached_result = cached
            if now - timestamp <= self.cache_ttl and cached_limit >= effective_limit:
                return SearchResult(
                    items=tuple(cached_result.items[:effective_limit]),
                    errors=tuple(cached_result.errors),
                    sources_queried=tuple(cached_result.sources_queried),
                )
        selected = self._select(source)
        raw_results = await asyncio.gather(
            *(candidate.search(normalized_query, effective_limit) for candidate in selected),
            return_exceptions=True,
        )
        errors: list[dict[str, Any]] = []
        usable: list[tuple[HubSource, list[HubSkill]]] = []
        for candidate, result in zip(selected, raw_results, strict=False):
            if isinstance(result, BaseException):
                error: dict[str, Any] = {
                    "source": candidate.name,
                    "type": type(result).__name__,
                    "error": str(result),
                }
                if isinstance(result, HubError):
                    error["code"] = result.code
                errors.append(error)
                continue
            if not isinstance(result, list):
                errors.append({
                    "source": candidate.name,
                    "type": "HubSourceError",
                    "error": "source search did not return a list",
                })
                continue
            usable.append((candidate, result))
        merged = self._merge(usable, normalized_query)
        result = SearchResult(
            items=tuple(merged),
            errors=tuple(errors),
            sources_queried=tuple(candidate.name for candidate in selected),
        )
        self.cache[cache_key] = (now, effective_limit, result)
        return SearchResult(
            items=tuple(result.items[:effective_limit]),
            errors=result.errors,
            sources_queried=result.sources_queried,
        )

    def invalidate(self) -> None:
        """Drop every cached query/source result."""
        self.cache.clear()
