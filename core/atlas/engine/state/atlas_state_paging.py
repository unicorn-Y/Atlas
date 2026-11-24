"""Turn-aligned cold-history paging for SessionDB.

Display history is a flat row stream; a "turn" is one user message plus every
assistant/tool row that answers it, up to (but excluding) the next user
message. Paging by row count therefore cuts assistant tool calls away from
their tool results whenever the cut lands mid-turn — the UI then renders an
unpaired call, and a resumed prompt can replay a tool result with no owner.

This mixin pages by *turn* instead: a page always starts on a turn-start row
(a user message, including a compaction continuation summary) or at the very
beginning of the segment, and always extends to the newest row, so every
assistant ``tool_calls`` row inside a page keeps its ``tool`` results. The
cursor returned to the caller is itself a turn-start row: the next older page
begins strictly before it, so pages meet without overlap and without a gap.

The page is cut over the materialised display projection
(``display_order`` groups, one row per logical message), which is what the
transcript UI paints; compaction copies of the same message never inflate a
page. Rows are decoded through the same helper every other reader uses.
"""

from __future__ import annotations

from typing import Any, Optional

__all__ = ["SessionPagingMixin"]

#: Display rows fetched per keyset step. Big enough that a normal page is one
#: query, small enough that a huge single turn does not allocate the session
#: twice while scanning backwards.
_PAGE_CHUNK = 500


class SessionPagingMixin:
    """Cold-history paging cut on user-turn boundaries."""

    @staticmethod
    def _is_turn_start_row(row: dict[str, Any]) -> bool:
        """A user row starts a turn; a compaction continuation summary is a user row too.

        Tool results never do: cutting at one would separate a call from its
        result, which is exactly the failure this module exists to prevent.
        """
        return str(row.get("role") or "") == "user"

    @staticmethod
    def _external_message_id(row: dict[str, Any]) -> str:
        """The id callers pass back as ``before_id`` (durable uid when present)."""
        return str(row.get("message_uid") or row.get("id") or "")

    def get_message_turn_page(
        self, session_id: str, *, limit_turns: int = 20, before_id: Optional[str] = None,
        include_compacted: bool = True, include_inactive: bool = False,
    ) -> dict[str, Any]:
        """Return the newest ``limit_turns`` complete turns older than ``before_id``.

        ``before_id`` is either a numeric row id or a ``message_uid`` (the
        Atlas-facing message ``id``); an unknown id raises ``ValueError`` rather
        than silently restarting at the newest page, because a silent restart is
        indistinguishable from a duplicated page in the UI.

        Returns ``messages`` in chronological order plus the paging cursor:
        ``has_more`` and ``next_before_id`` (pass it back as ``before_id``). The
        page never starts mid-turn and never separates an assistant tool call
        from its tool result; when the segment is exhausted the cursor is None.
        """
        if isinstance(limit_turns, bool) or not isinstance(limit_turns, int) or limit_turns < 1:
            raise ValueError("limit_turns must be a positive integer")
        if limit_turns > 1000:
            raise ValueError("limit_turns must not exceed 1000")
        if before_id is not None and not str(before_id).strip():
            raise ValueError("before_id must not be empty")

        if include_compacted and not include_inactive and self._ensure_display_order(session_id):
            return self._turn_page_from_display(
                session_id, limit_turns=limit_turns, before_id=before_id)
        return self._turn_page_from_loaded(
            session_id, limit_turns=limit_turns, before_id=before_id,
            include_compacted=include_compacted, include_inactive=include_inactive)

    # -- indexed display projection -------------------------------------

    def _display_page_offset(self, session_id: str, before_id: Optional[str]) -> int:
        """Number of display groups newer than *before_id* (0 = start at newest)."""
        if before_id is None:
            return 0
        target = str(before_id)
        params: list[Any] = [session_id]
        conditions = ["(id = ? OR message_uid = ?)"]
        try:
            params.extend([int(target), target])
        except (TypeError, ValueError):
            params.extend([-1, target])
        row = self._read_one(
            "SELECT display_order FROM messages WHERE session_id = ? AND "
            + conditions[0]
            + " AND (active = 1 OR compacted = 1)"
            + " ORDER BY active DESC, id DESC LIMIT 1",
            tuple(params),
        )
        if row is None:
            raise ValueError(f"before_id {target!r} is not a message of session {session_id!r}")
        display_order = row[0]
        if display_order is None:
            # An indexed read would page rows that the display projection has
            # not folded yet; the caller falls back to the loaded path.
            raise LookupError("display_order is not available for this session")
        count_row = self._read_one(
            "SELECT COUNT(*) FROM (SELECT DISTINCT display_order FROM messages "
            "WHERE session_id = ? AND (active = 1 OR compacted = 1) AND display_order > ?)",
            (session_id, int(display_order)),
        )
        return int(count_row[0]) if count_row else 0

    def _turn_page_from_display(
        self, session_id: str, *, limit_turns: int, before_id: Optional[str],
    ) -> dict[str, Any]:
        try:
            offset = self._display_page_offset(session_id, before_id)
        except LookupError:
            return self._turn_page_from_loaded(
                session_id, limit_turns=limit_turns, before_id=before_id,
                include_compacted=True, include_inactive=False)

        collected: list[dict[str, Any]] = []  # newest -> oldest
        boundaries: list[dict[str, Any]] = []
        exhausted = False
        with self._read_ctx() as conn:
            while True:
                if len(boundaries) >= limit_turns:
                    cut_index = next(
                        (index for index, row in enumerate(collected)
                         if row.get("id") == boundaries[limit_turns - 1].get("id")),
                        len(collected) - 1,
                    )
                    # The cursor is the row immediately older than the page's
                    # oldest turn start; it must already be in hand, and a
                    # short chunk means the segment ended before it.
                    if cut_index < len(collected) - 1 or exhausted:
                        break
                rows = self._display_rows_from_conn(
                    conn, session_id, limit=_PAGE_CHUNK, offset=offset, latest=True)
                if not rows:
                    exhausted = True
                    break
                decoded = [
                    self._row_to_message_dict(row, warn_context="get_message_turn_page", summary_flag=True)
                    for row in rows
                ]
                # ``_display_rows_from_conn(latest=True)`` yields one chunk in
                # ascending order; the page walk needs newest first.
                for row in reversed(decoded):
                    collected.append(row)
                    if self._is_turn_start_row(row):
                        boundaries.append(row)
                if len(rows) < _PAGE_CHUNK:
                    exhausted = True
                offset += len(rows)
                if exhausted and len(boundaries) < limit_turns:
                    break
        return self._turn_page_payload(
            session_id, collected, boundaries, exhausted=exhausted,
            limit_turns=limit_turns, include_compacted=True)

    # -- fallback for unindexed/legacy segments -------------------------

    def _turn_page_from_loaded(
        self, session_id: str, *, limit_turns: int, before_id: Optional[str],
        include_compacted: bool, include_inactive: bool,
    ) -> dict[str, Any]:
        """Slice an already-materialised transcript (legacy store, or ``include_compacted=False``)."""
        messages = self.get_messages(
            session_id, include_compacted=include_compacted, include_inactive=include_inactive)
        if before_id is not None:
            anchor = next(
                (index for index, item in enumerate(messages)
                 if self._external_message_id(item) == str(before_id)
                 or str(item.get("id")) == str(before_id)),
                None)
            if anchor is None:
                raise ValueError(f"before_id {before_id!r} is not a message of session {session_id!r}")
            # Inclusive: the cursor row itself belongs to the next older page; a
            # mid-turn cursor is walked back to its turn start below.
            messages = messages[:anchor + 1]
        collected = list(reversed(messages))  # newest -> oldest
        boundaries = [row for row in collected if self._is_turn_start_row(row)]
        # ``get_messages`` returned every row at/older than the cursor, so no
        # unfetched older row exists: an old cut means the segment ended.
        return self._turn_page_payload(
            session_id, collected, boundaries, exhausted=True,
            limit_turns=limit_turns, include_compacted=include_compacted)

    @staticmethod
    def _turn_page_payload(
        session_id: str, collected: list[dict[str, Any]], boundaries: list[dict[str, Any]], *,
        exhausted: bool, limit_turns: int, include_compacted: bool,
    ) -> dict[str, Any]:
        if len(boundaries) >= limit_turns:
            cut = boundaries[limit_turns - 1]
            cut_id = cut.get("id")
            cut_index = next(
                (index for index, row in enumerate(collected) if row.get("id") == cut_id),
                len(collected) - 1,
            )
            page_descending = collected[:cut_index + 1]
            # Cursor = the row immediately older than the page's oldest turn
            # start. Passing it back includes that row (inclusive) and the scan
            # walks back to its turn start, so pages meet without overlap or gap.
            if cut_index < len(collected) - 1:
                has_more = True
                next_before_id = SessionPagingMixin._external_message_id(collected[cut_index + 1])
            else:
                has_more = False
                next_before_id = None
        else:
            page_descending = collected
            has_more = not exhausted
            next_before_id = (
                SessionPagingMixin._external_message_id(collected[-1]) if has_more and collected else None)
        messages = list(reversed(page_descending))
        return {
            "session_id": session_id,
            "messages": messages,
            "turn_count": sum(1 for row in messages if SessionPagingMixin._is_turn_start_row(row)),
            "complete_turns": True,
            "starts_at_turn_boundary": bool(messages) and SessionPagingMixin._is_turn_start_row(messages[0]),
            "has_more": has_more,
            "next_before_id": next_before_id,
            "include_compacted": include_compacted,
        }