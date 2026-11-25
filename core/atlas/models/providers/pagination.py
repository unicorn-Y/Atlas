"""Model-list pagination helpers (pure: callers own the HTTP call).

Anthropic's ``/v1/models`` is cursor-paginated with a **default page of 20**
models — smaller than the live catalog, so a single request silently truncates
the picker. The helpers here follow ``has_more``/``last_id`` until the final
page, with the same loop protection as the reference implementation: a repeated
or non-string cursor ends pagination instead of spinning forever.

``iter_model_pages(fetch_page)`` never performs I/O itself; ``fetch_page`` is a
callable taking the cursor (``None`` for the first page) and returning the
decoded JSON dict. That keeps the pagination policy testable against a plain
function and usable with any client.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Iterator
from urllib.parse import urlencode

#: Anthropic's default page size; request the maximum instead so a full catalog
#: needs fewer round trips. The follow-up logic below is what keeps it correct.
ANTHROPIC_DEFAULT_PAGE_SIZE = 20
ANTHROPIC_MAX_PAGE_SIZE = 1000
ANTHROPIC_MAX_PAGES = 20
ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"


def anthropic_models_url(
    base_url: str | None = None,
    *,
    after_id: str | None = None,
    limit: int = ANTHROPIC_MAX_PAGE_SIZE,
) -> str:
    """Anthropic ``/v1/models`` page URL, continuing after *after_id* when given."""
    endpoint = str(base_url or ANTHROPIC_DEFAULT_BASE_URL).strip().rstrip("/")
    url = endpoint + ("/models" if endpoint.endswith("/v1") else "/v1/models")
    params: dict[str, Any] = {"limit": int(limit)}
    if after_id:
        params["after_id"] = str(after_id)
    return url + ("&" if "?" in url else "?") + urlencode(params)


def next_cursor(page: Any, seen_cursors: set[str] | None = None) -> str | None:
    """``last_id`` to continue from, or ``None`` when the page is final.

    Ends on: ``has_more`` not exactly ``True``, a missing/blank/non-string
    ``last_id``, or a cursor already seen (a repeating cursor would loop).
    """
    if not isinstance(page, dict) or page.get("has_more") is not True:
        return None
    last_id = page.get("last_id")
    if not isinstance(last_id, str) or not last_id:
        return None
    seen = seen_cursors if seen_cursors is not None else set()
    if last_id in seen:
        return None
    seen.add(last_id)
    return last_id


def model_ids_from_page(page: Any) -> list[str]:
    """Model ids in one decoded page (Anthropic/OpenAI ``{"data": [{"id": ...}]}``)."""
    if not isinstance(page, dict):
        return []
    items = page.get("data")
    ids: list[str] = []
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict):
            model_id = item.get("id")
            if isinstance(model_id, str) and model_id:
                ids.append(model_id)
    return ids


def iter_model_pages(
    fetch_page: Callable[[str | None], Any],
    *,
    max_pages: int = ANTHROPIC_MAX_PAGES,
    seen_cursors: set[str] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> Iterator[dict]:
    """Yield decoded pages from *fetch_page*, following ``has_more``/``last_id``.

    ``fetch_page(cursor)`` is called with ``None`` first, then each cursor.
    Exceptions propagate unless ``on_error`` is supplied (then iteration stops
    after the callback so a flaky page cannot wedge a picker refresh).
    """
    cursor: str | None = None
    seen = seen_cursors if seen_cursors is not None else set()
    for _ in range(max(1, int(max_pages))):
        try:
            page = fetch_page(cursor)
        except Exception as exc:  # noqa: BLE001 - caller decides how loud a page failure is
            if on_error is not None:
                on_error(exc)
                return
            raise
        if isinstance(page, dict):
            yield page
        cursor = next_cursor(page, seen)
        if cursor is None:
            return


def collect_model_ids(
    fetch_page: Callable[[str | None], Any],
    *,
    max_pages: int = ANTHROPIC_MAX_PAGES,
    seen_cursors: set[str] | None = None,
) -> list[str]:
    """All model ids across pages, de-duplicated preserving first-seen order."""
    ids: list[str] = []
    seen_ids: set[str] = set()
    for page in iter_model_pages(fetch_page, max_pages=max_pages, seen_cursors=seen_cursors):
        for model_id in model_ids_from_page(page):
            if model_id not in seen_ids:
                seen_ids.add(model_id)
                ids.append(model_id)
    return ids


def paginate_offset_items(items: Iterable[Any], page_size: int) -> list[list[Any]]:
    """Split items into offset-style pages (``offset``/``limit`` providers)."""
    size = max(1, int(page_size))
    batch: list[Any] = []
    pages: list[list[Any]] = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            pages.append(batch)
            batch = []
    if batch:
        pages.append(batch)
    return pages


__all__ = [
    "ANTHROPIC_DEFAULT_BASE_URL",
    "ANTHROPIC_DEFAULT_PAGE_SIZE",
    "ANTHROPIC_MAX_PAGES",
    "ANTHROPIC_MAX_PAGE_SIZE",
    "anthropic_models_url",
    "collect_model_ids",
    "iter_model_pages",
    "model_ids_from_page",
    "next_cursor",
    "paginate_offset_items",
]