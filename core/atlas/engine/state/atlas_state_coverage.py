# ported from hermes-agent@c9e076b atlas_state_coverage.py (MIT)
"""Held-row coverage resolution for in-place compaction: which durable rows the compressor actually held.

Names carried-forward dicts, id-less held dicts and the rows an alternation repair merged, dropped or
folded, so ``archive_and_compact`` archives exactly those (or falls back to the watermark when a durable
held row cannot be named). Mixin bound via the MRO next to SessionMessagesMixin, which owns the writes.

Also the public conversation-coverage report/repair over the durable transcript (merged user runs,
retired/inactive rows, uncounted merged rows, tail originals) and the ONE canonical display projection
shared with ``agent.transcript_repair``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from atlas.engine.state.timefmt import coerce_epoch
from atlas.engine.state.atlas_state_common import _placeholders
from atlas.engine.state.atlas_state_messages import _parse_tool_calls


class SessionCoverageMixin:
    """Coverage helpers for SessionDB; relies on SessionMessagesMixin's codec/identity helpers."""

    def _resolve_carried_row_ids(
        self, conn, session_id: str, carried_messages: list[dict[str, Any]],
    ) -> list[int]:
        """Resolve byte-identical carried-forward live dicts to their ACTIVE durable originals.

        _row_id is authoritative when the message carries it and the stored identity still matches.
        Resume surfaces that intentionally omit row ids fall back to a UNIQUE
        (role/content/tool identity, timestamp) match. Ambiguous or timestamp-less fallbacks are left
        as compacted history rather than risking a false rewind classification.
        """
        if not carried_messages:
            return []
        carried: list[tuple[tuple[Any, ...], Any, Any]] = []
        for message in carried_messages:
            if not isinstance(message, dict):
                continue
            identity = self._row_identity(
                message.get("role", "unknown"), message.get("content"), message.get("tool_call_id"),
                _parse_tool_calls(message.get("tool_calls")))
            row_id = message.get("_row_id")
            if not (isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0):
                row_id = None
            carried.append((identity, row_id, message.get("timestamp")))

        def _index(ids: Optional[list[int]]):
            by_id: dict[int, tuple[Any, ...]] = {}
            by_key: dict[tuple[Any, ...], list[int]] = {}
            narrow = f" AND id IN ({_placeholders(ids)})" if ids else ""
            for row in conn.execute(
                "SELECT id, role, content, tool_call_id, tool_calls, timestamp FROM messages "
                f"WHERE session_id = ? AND active = 1{narrow} ORDER BY id",
                (session_id, *(ids or ())),
            ).fetchall():
                rid = int(row["id"])
                by_id[rid] = self._row_identity(
                    row["role"], self._decode_content(row["content"]), row["tool_call_id"],
                    _parse_tool_calls(row["tool_calls"]))
                ts = coerce_epoch(row["timestamp"], field="message timestamp")
                if ts is not None:
                    by_key.setdefault((*by_id[rid], ts), []).append(rid)
            return by_id, by_key

        # The common micro pass carries dicts that all hold a matching _row_id, so the identity
        # check only needs those rows; a full active-row scan is reserved for the fallbacks.
        row_ids = [row_id for _, row_id, _ in carried if row_id is not None]
        by_id, by_key = _index(row_ids if len(row_ids) == len(carried) else None)
        if len(row_ids) == len(carried) and any(by_id.get(rid) != ident for ident, rid, _ in carried):
            by_id, by_key = _index(None)

        resolved: list[int] = []
        for identity, row_id, raw_timestamp in carried:
            if row_id is not None and by_id.get(row_id) == identity:
                resolved.append(row_id)
                continue
            timestamp = coerce_epoch(raw_timestamp, field="message timestamp")
            if timestamp is None:
                continue
            matches = by_key.get((*identity, timestamp), [])
            if len(matches) == 1:
                resolved.append(matches[0])
        return list(dict.fromkeys(resolved))

    def _matching_active_ids(self, conn, session_id: str, message: dict[str, Any]) -> list[int]:
        """Active row ids whose stored role and content equal *message*. Empty when it was never persisted."""
        content = message.get("content")
        if not isinstance(content, str):
            return []
        stored = self._encode_content(self._loaded_view_content(message.get("role", "unknown"), content))
        return [int(row["id"]) for row in conn.execute(
            "SELECT id FROM messages WHERE session_id = ? AND active = 1 AND role = ? AND content = ?",
            (session_id, message.get("role"), stored)).fetchall()]

    def _matching_retired_ids(
        self, conn, session_id: str, retired: dict[str, Any], watermark: Optional[int] = None,
    ) -> list[int]:
        """Active rows equal to a row the alternation repair retired without an id.

        Matched on role, loaded-view content (an empty assistant stores ``None`` or ``""``), tool_call_id
        and the ids of its tool calls. Only rows at or below *watermark*: the repair ran on a load taken
        before the snapshot, so a later equal row is another surface's append.
        """
        role = str(retired.get("role") or "")
        bound = watermark is not None
        rows = conn.execute(
            "SELECT id, content, tool_call_id, tool_calls FROM messages WHERE session_id = ? AND active = 1 "
            f"AND role = ?{' AND id <= ?' if bound else ''} ORDER BY id",
            (session_id, role, *((int(watermark),) if bound else ()))).fetchall()
        want_calls = list(retired.get("tool_call_ids") or ())
        matches = []
        for row in rows:
            content = self._loaded_view_content(role, self._decode_content(row["content"]))
            if (content or None) != (retired.get("content") or None):
                continue
            if (row["tool_call_id"] or None) != (retired.get("tool_call_id") or None):
                continue
            calls = _parse_tool_calls(row["tool_calls"]) or []
            ids = [call.get("id") for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
            if ids != want_calls:
                continue
            matches.append(int(row["id"]))
        return matches

    def _merged_user_run(
        self, conn, session_id: str, message: dict[str, Any], watermark: Optional[int] = None,
    ) -> Optional[list[int]]:
        """Active rows an alternation repair merged into *message*: ``[]`` for none, None when ambiguous.

        A reload without row ids turns a durable ``user;user`` pair (a prompt that never got its reply)
        into one dict equal to neither row. Read as an unpersisted turn, its rows would be re-sequenced
        after the compacted set like concurrent appends, behind the turn that is running.
        Only a dict the repair stamped: a prompt that was never persisted can carry the same text as
        rows another surface appended, and those were never held.
        Only rows at or below *watermark*: the repair ran on a load taken before the snapshot, so a
        run appended later that joins to the same text is another surface's, not the merged one.
        """
        from atlas.engine.agent.conversation_compression_archive import MERGED_DURABLE_ROWS, OWN_ROW, RETIRED_DURABLE_ROWS

        content, width = message.get("content"), message.get(MERGED_DURABLE_ROWS)
        if message.get("role") != "user" or not isinstance(content, str) or type(width) is not int or width < 2:
            return []
        from atlas.engine.state.message_timestamps import strip_leading_message_timestamps

        content, _ = strip_leading_message_timestamps(content)
        bound = watermark is not None
        rows = [
            (int(row["id"]), row["role"], self._loaded_view_content(row["role"], self._decode_content(row["content"])))
            for row in conn.execute(
                f"SELECT id, role, content FROM messages WHERE session_id = ? AND active = 1"
                f"{' AND id <= ?' if bound else ''} ORDER BY id",
                (session_id, *((int(watermark),) if bound else ()))).fetchall()]
        # Dropping an orphan can make user rows adjacent only in the repaired view.
        # Skip only uniquely proved retired originals, never arbitrary intervening rows.
        retired_ids = set()
        for retired in message.get(RETIRED_DURABLE_ROWS) or ():
            if retired.get(OWN_ROW):
                continue
            matches = self._matching_retired_ids(conn, session_id, retired, watermark)
            if len(matches) != 1:
                return None
            retired_ids.update(matches)
        rows = [row for row in rows if row[0] not in retired_ids]
        runs: list[list[int]] = []
        for start in range(len(rows)):
            merged = ""
            for end in range(start, len(rows)):
                _row_id, role, part = rows[end]
                if role != "user" or not isinstance(part, str):
                    break
                merged = f"{merged}\n\n{part}" if merged and part else (merged or part)
                if not content.startswith(merged):
                    break
                if end - start + 1 == width:
                    if merged == content:
                        runs.append([rows[i][0] for i in range(start, end + 1)])
                    break
        if len(runs) > 1:
            return None
        return runs[0] if runs else []

    def _proved_coverage(
        self, conn, session_id: str, covered_ids: Optional[list[int]],
        unresolved_held: Optional[list[dict[str, Any]]], watermark: Optional[int] = None,
    ) -> Optional[tuple[list[int], set[int]]]:
        """``(ids safe to archive as summarized, ids merged into another held dict)``, or None when
        a durable held row cannot be named.

        An unresolved dict that still carries the persist marker was loaded from the DB.
        Failing to name it means the watermark path, which archives the rows the compressor
        saw, including ones whose ids were stripped. A marker-less miss is an unpersisted
        turn: it names nothing, and it is not a reason to abandon the ids we do have.
        Several active rows with the same content are ambiguous, so that also abandons,
        and so does a merged dict whose run cannot be named.
        The second set holds only merges the caller could not count: a dict that lists its
        own ``_absorbed_row_ids`` is already counted in ``tail_count``.
        """
        if covered_ids is None:
            return None
        from atlas.engine.agent.context_compressor import _DB_PERSISTED_MARKER
        from atlas.engine.agent.conversation_compression_archive import (
            ABSORBED_ROW_IDS, MERGED_DURABLE_ROWS, OWN_ROW, RETIRED_DURABLE_ROWS, RETIRED_ROW)

        proved = [int(row_id) for row_id in covered_ids if isinstance(row_id, int) and row_id > 0]
        merged_away: set[int] = set()
        for message in unresolved_held or ():
            if not isinstance(message, dict):
                continue
            if message.get(RETIRED_ROW):
                # A row the repair dropped behind another held dict: that dict stands for it in the tail.
                # The dict's own row, recorded before a fold rewrote its text, is its own tail slot.
                matches = self._matching_retired_ids(conn, session_id, message, watermark)
                if len(matches) != 1:
                    return None
                proved.extend(matches)
                if not message.get(OWN_ROW):
                    merged_away.update(matches)
                continue
            # A folded assistant's own row is named by its OWN_ROW record above. Its combined text never
            # existed in storage, so matching it by content could only claim another surface's row.
            if any(isinstance(row, dict) and row.get(OWN_ROW) for row in message.get(RETIRED_DURABLE_ROWS) or ()):
                continue
            # The stamp is provenance and text is not: a surface may have re-rendered the dict since the
            # repair (gateway timestamps), and a later row can equal the merged text. So the run is
            # resolved first, and a stamped dict that names none is still durable, never an unpersisted turn.
            run = self._merged_user_run(conn, session_id, message, watermark)
            if message.get(MERGED_DURABLE_ROWS) and not run:
                return None
            matches = [] if run else self._matching_active_ids(conn, session_id, message)
            if len(matches) > 1 or (
                    message.get(_DB_PERSISTED_MARKER) and len(matches) != 1 and not run):
                return None
            proved.extend(matches or run)
            merged_away.update(set(run[1:]) - set(message.get(ABSORBED_ROW_IDS) or ()))
        return list(dict.fromkeys(proved)), merged_away

    @staticmethod
    def _uncounted_merged_rows(tail: list[dict[str, Any]]) -> int:
        """Durable rows behind the carried *tail* beyond one per dict, for the positional rewind.

        The watermark path cannot name a merged dict's run, so it widens by the stamp, less the
        rows the dict lists in ``_absorbed_row_ids``: those are already counted in ``tail_count``.
        Rows the repair dropped behind a dict, or folded into an assistant turn, on a reload
        without ids are in neither, so their count is added. A dict that holds a ``_row_id`` was
        written back as a single row by an earlier compaction.
        """
        from atlas.engine.agent.conversation_compression_archive import ABSORBED_ROW_IDS, MERGED_DURABLE_ROWS, UNNAMED_DURABLE_ROWS

        def behind(message: dict[str, Any]) -> int:
            merged, unnamed = message.get(MERGED_DURABLE_ROWS), message.get(UNNAMED_DURABLE_ROWS)
            unlisted = merged - 1 - len(message.get(ABSORBED_ROW_IDS) or ()) if type(merged) is int else 0
            return max(0, unlisted) + (unnamed if type(unnamed) is int else 0)

        return sum(
            behind(message) for message in tail
            if isinstance(message, dict) and not isinstance(message.get("_row_id"), int))

    @staticmethod
    def _tail_originals(covered_active: list[int], tail_count: int, merged_away: set[int]) -> list[int]:
        """Newest rows behind *tail_count* carried dicts; a dict that merged rows stands for each of them."""
        width = int(tail_count)
        while True:
            window = covered_active[-width:]
            need = int(tail_count) + sum(1 for row_id in window if row_id in merged_away)
            if need <= width or width >= len(covered_active):
                return window
            width = need

    # ── Canonical display projection ────────────────────────────────────────────────────────────────

    def canonical_display_projection(self, message: Mapping[str, Any]) -> dict[str, Any]:
        """The ONE display projection of a message dict: delegates to ``agent.transcript_repair``.

        Reuses the store's existing ``display_identity``/``display_kind``/``display_metadata`` semantics
        (compaction carriers are hidden, user carriers project their live ask, model-only tool rows stay
        out of display projections) instead of re-deriving them here; the append/repair path and this
        read/repair surface therefore can never disagree about one logical row.
        """
        from atlas.engine.agent.transcript_repair import canonical_display_projection
        return canonical_display_projection(message)

    def display_identity_for_row(self, row: Mapping[str, Any]) -> bytes:
        """The durable ``display_identity`` a ``SELECT *`` messages row has (or must have)."""
        return self._display_identity(self._display_dedupe_key(row))

    @staticmethod
    def _fold_compaction_carrier_identity(row: Mapping[str, Any], key: Any, first_by_uid: dict) -> Any:
        """A compaction carrier's display identity folds to the first row sharing its ``message_uid``.

        The carrier keeps its message's uid but not its content (the prior tail is wrapped around the
        summary), so it is a copy of the first row with that uid and must render once — the reference
        display projection's carrier rule. Only the summary carrier folds; a rewritten non-carrier copy
        (a pruned tool stub) keeps its archived original visible.
        """
        uid = row["message_uid"]
        if not uid:
            return key
        if row["_compressed_summary"]:
            return first_by_uid.get(uid, key)
        first_by_uid.setdefault(uid, key)
        return key

    def display_identities_for_rows(self, rows: list[Mapping[str, Any]]) -> dict[int, bytes]:
        """``{row id: canonical display identity}`` for visible rows in ``id`` order, carrier-folded.

        The identity the repair path writes and the display projections group by: the recomputed display
        key, with a compaction carrier reusing its message uid's first copy identity so a generation split
        cannot paint the same logical message twice.
        """
        first_by_uid: dict[Any, Any] = {}
        identities: dict[int, bytes] = {}
        for row in rows:
            key = self._fold_compaction_carrier_identity(
                row, self._display_dedupe_key(row), first_by_uid)
            identities[int(row["id"])] = self._display_identity(key)
        return identities

    # ── Conversation coverage: report and explicit repair ───────────────────────────────────────────

    @staticmethod
    def _coverage_rows_by_role(rows: list[Any], predicate) -> dict[str, int]:
        return dict(Counter(str(row["role"]) for row in rows if predicate(row)))

    def validate_conversation_coverage(self, session_id: str) -> dict[str, Any]:
        """Report the durable coverage invariants of one conversation (read-only, never mutates).

        Counts per role for active / inactive(archived=True) / retired(``active=0, compacted=0``) rows,
        names every merged user run (consecutive active user rows a reload merges into one turn), the
        uncounted merged rows behind it, the tail originals (active rows a compaction generation carried),
        and the structural gaps: duplicate ACTIVE ``message_uid`` rows (a retried turn that resolved to two
        logical rows), split display generations, orphan tool results (no preceding call) and unpaired
        tool calls (no result before the next user turn). ``ok`` is False only for structural gaps; a
        merged run is a legitimate durable shape and is reported for the explicit repair, not flagged.
        """
        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must not be empty")
        rows = self._read_all(
            "SELECT id, role, active, compacted, message_uid, tool_call_id, tool_calls, tool_call_uids, "
            "display_identity, display_order, content, _compressed_summary, display_kind "
            "FROM messages WHERE session_id = ? ORDER BY id", (session_id,))
        active = [row for row in rows if int(row["active"] or 0) == 1]
        archived = [row for row in rows if int(row["active"] or 0) == 0 and int(row["compacted"] or 0) == 1]
        retired = [row for row in rows if int(row["active"] or 0) == 0 and int(row["compacted"] or 0) == 0]

        merged_runs: list[list[int]] = []
        run: list[int] = []
        for row in rows:
            if int(row["active"] or 0) != 1:
                continue
            is_user_turn = row["role"] == "user" and not row["_compressed_summary"] \
                and row["display_kind"] != "hidden"
            if is_user_turn:
                run.append(int(row["id"]))
                continue
            if len(run) > 1:
                merged_runs.append(run)
            run = []
        if len(run) > 1:
            merged_runs.append(run)

        uid_groups: dict[str, list[int]] = {}
        for row in active:
            if row["message_uid"]:
                uid_groups.setdefault(row["message_uid"], []).append(int(row["id"]))
        duplicate_active_uids = [ids for ids in uid_groups.values() if len(ids) > 1]

        identity_groups: dict[bytes, list[int]] = {}
        order_by_id: dict[int, int] = {}
        active_by_id: dict[int, bool] = {}
        for row in rows:
            row_id = int(row["id"])
            order_by_id[row_id] = int(row["display_order"] if row["display_order"] is not None else row_id)
            active_by_id[row_id] = int(row["active"] or 0) == 1
            if row["display_identity"] is not None and (int(row["active"] or 0) or int(row["compacted"] or 0)):
                identity_groups.setdefault(bytes(row["display_identity"]), []).append(row_id)
        split_display_generations = [
            ids for ids in identity_groups.values()
            if len({order_by_id[row_id] for row_id in ids}) > 1]

        orphan_results: list[int] = []
        unpaired_calls: list[int] = []
        pending_alias: dict[str, tuple[int, int]] = {}
        aliases_by_call: dict[tuple[int, int], list[str]] = {}
        for row in active:
            role = row["role"]
            if role == "user":
                pending_alias.clear()
                aliases_by_call.clear()
                continue
            if role == "assistant":
                from atlas.engine.agent.transcript_repair import tool_occurrence_aliases
                for index, call in enumerate(_parse_tool_calls(row["tool_calls"]) or []):
                    if not isinstance(call, dict):
                        continue
                    key = (int(row["id"]), index)
                    aliases = list(tool_occurrence_aliases(call))
                    aliases_by_call[key] = aliases
                    for alias in aliases:
                        pending_alias[alias] = key  # the nearest call shadows an earlier occurrence
                continue
            if role != "tool" or not row["tool_call_id"]:
                continue
            from atlas.engine.agent.transcript_repair import tool_occurrence_aliases
            matched = {pending_alias[alias] for alias in tool_occurrence_aliases(str(row["tool_call_id"]))
                       if alias in pending_alias}
            if not matched:
                orphan_results.append(int(row["id"]))
                continue
            for key in matched:
                for alias in aliases_by_call.pop(key, ()):
                    pending_alias.pop(alias, None)
        unpaired_calls = sorted({row_id for row_id, _index in pending_alias.values()})

        tail_originals = sorted({
            row_id for ids in identity_groups.values() if len(ids) > 1
            for row_id in ids if active_by_id.get(row_id)
        })

        uncounted_merged_rows = sum(len(group) - 1 for group in merged_runs)
        gaps: list[str] = []
        if duplicate_active_uids:
            gaps.append("duplicate_active_message_uid")
        if split_display_generations:
            gaps.append("split_display_generation")
        if orphan_results:
            gaps.append("orphan_tool_result")
        if unpaired_calls:
            gaps.append("unpaired_tool_call")
        return {
            "session_id": session_id,
            "ok": not gaps,
            "active_rows": len(active),
            "inactive_rows": len(rows) - len(active),
            "archived_rows": len(archived),
            "retired_rows": len(retired),
            "active_by_role": self._coverage_rows_by_role(active, lambda row: True),
            "inactive_by_role": self._coverage_rows_by_role(rows, lambda row: int(row["active"] or 0) != 1),
            "merged_user_runs": merged_runs,
            "uncounted_merged_rows": uncounted_merged_rows,
            "tail_originals": tail_originals,
            "duplicate_active_message_uids": duplicate_active_uids,
            "split_display_generations": split_display_generations,
            "orphan_tool_result_ids": orphan_results,
            "unpaired_tool_call_ids": unpaired_calls,
            "gaps": gaps,
        }

    def repair_tool_occurrence_identity(self, session_id: str) -> dict[str, int]:
        """Durably pair ACTIVE legacy tool results with their call occurrence (idempotent).

        Wraps ``agent.transcript_repair.repair_tool_occurrence_uids`` in one write transaction; a second
        run changes nothing. Only a NULL ``tool_call_uid`` on an active row is written, so a concurrent
        winner's value is adopted and no inactive row is resurrected.
        """
        from atlas.engine.agent.transcript_repair import repair_tool_occurrence_uids
        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must not be empty")
        return self._execute_write(lambda conn: repair_tool_occurrence_uids(conn, session_id))

    def repair_conversation_coverage(self, session_id: str) -> dict[str, Any]:
        """Explicitly repair the structural coverage gaps of one conversation; idempotent.

        * pairs active legacy tool results with their call occurrence (durable ``tool_call_uid``);
        * collapses duplicate ACTIVE ``message_uid`` rows a retried turn may have left, keeping the newest
          row active and soft-retiring the older copies (``active=0, compacted=0``, exactly the rewind
          shape — rows are retained, never deleted, and an inactive row is never resurrected);
        * re-folds split display generations through the store's own reconciler.

        A change appends one ``messages.deactivated`` event (the append-only projection's rebase marker)
        in the SAME transaction, so a derived history sees the relocation. Returns the before/after report
        plus the repair counts; the second run reports ``changed: False``.
        """
        from atlas.engine.agent.transcript_repair import repair_tool_occurrence_uids

        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must not be empty")
        before = self.validate_conversation_coverage(session_id)

        def _do(conn):
            uid_counts = repair_tool_occurrence_uids(conn, session_id)
            # Recompute inside the transaction: a concurrent append between the read-only report and this
            # write must not decide which rows are duplicates. Keep the NEWEST active row per message uid.
            rows = conn.execute(
                "SELECT id, message_uid FROM messages WHERE session_id = ? AND active = 1 "
                "AND message_uid IS NOT NULL ORDER BY id", (session_id,)).fetchall()
            latest: dict[str, int] = {}
            for row in rows:
                latest[str(row["message_uid"])] = int(row["id"])  # id order: the last wins
            counts: dict[str, int] = {}
            for row in rows:
                counts[str(row["message_uid"])] = counts.get(str(row["message_uid"]), 0) + 1
            duplicate_rows = sorted(
                int(row["id"]) for row in rows
                if counts[str(row["message_uid"])] > 1 and int(row["id"]) != latest[str(row["message_uid"])])
            if duplicate_rows:
                conn.execute(
                    f"UPDATE messages SET active = 0, compacted = 0 WHERE session_id = ? AND active = 1 "
                    f"AND id IN ({_placeholders(duplicate_rows)})", (session_id, *duplicate_rows))
                self.append_session_event_with_cursor(conn, session_id, "messages.deactivated", {
                    "message_ids": duplicate_rows, "reason": "coverage_repair",
                })
                from atlas.engine.state.atlas_state_messages import _SET_COUNTERS_SQL
                message_count, tool_call_count = self._active_transcript_counts(conn, session_id)
                conn.execute(f"{_SET_COUNTERS_SQL} WHERE id = ?",
                             (message_count, tool_call_count, session_id))
            self._reconcile_display_orders(conn, session_id)
            return uid_counts, duplicate_rows

        uid_counts, deactivated = self._execute_write(_do)
        after = self.validate_conversation_coverage(session_id)
        return {
            "session_id": session_id,
            "changed": bool(uid_counts["updated"] or uid_counts["minted_assistant_uids"] or deactivated
                            or before["split_display_generations"]),
            "deactivated_message_ids": deactivated,
            "tool_occurrence_uids": uid_counts,
            "before": before,
            "after": after,
        }

