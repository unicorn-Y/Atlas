"""Bounded route-success learner used only to select safe cache warming targets."""

from collections import Counter


class RouteLearner:
    def __init__(self, *, max_routes: int = 128):
        self.max_routes = max(1, max_routes)
        self._success: Counter[tuple[str, str, str]] = Counter()
        self._failure: Counter[tuple[str, str, str]] = Counter()
        self._order: list[tuple[str, str, str]] = []

    def observe(self, route: tuple[str, str, str], *, success: bool) -> None:
        if route not in self._success and route not in self._failure:
            self._order.append(route)
        (self._success if success else self._failure)[route] += 1
        while len(self._order) > self.max_routes:
            expired = self._order.pop(0)
            self._success.pop(expired, None)
            self._failure.pop(expired, None)

    def eligible(self, route: tuple[str, str, str]) -> bool:
        return self._success[route] > self._failure[route]
