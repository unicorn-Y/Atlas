# ported from hermes-agent@c9e076b atlas_state_rewind.py (MIT)
"""Carrier-aware user-turn rewind (``/undo``, ``/retry``) — the ONE implementation behind the CLI, the
gateway and the TUI. Rewind is a persisted-history operation: the durable transcript is the authority,
the warm (in-memory) history only has to agree with it. A composite compaction carrier (retained
summary + live human ask in one row) keeps its hidden handoff scaffold as the new head.

Before anything is mutated the durable coverage is validated (target user index present, no unknown tool
result gaps in the retained prefix, a matching active-set digest), and a completed rewind appends its
``messages.deactivated`` event so the append-only projection stays causally consistent with the rows it
deactivated. Rows are soft-retired, never deleted.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger("atlas_state")

_HISTORY_CHANGED = "session history changed before the rewind could be persisted"


class RewindTargetUnavailableError(ValueError):
    """The requested user turn is not a rewindable target of the active transcript: no user turns, an
    ordinal past the newest one, a row that is not user-originated, or a plain turn where the caller
    required a compaction carrier. Surfaces map this to their own "nothing to undo" message."""


class RewindCoverageError(RuntimeError):
    """The durable transcript does not cover the rewind safely: the active set or target content changed
    between planning and the write, the warm history disagrees with it, or the retained prefix holds an
    unknown tool-result gap. Nothing is written; the caller may re-read and retry."""


def durable_active_digest(rows: List[Any]) -> str:
    """Digest of the active transcript's identity + payload: the rewind's durable coverage version.

    Callers pass ``(id, role, message_uid, content)`` tuples read from SQLite. Row ids catch a
    concurrent append/rewind, ``message_uid`` catches a re-issued generation, and the content digest
    catches an in-place rewrite — all three between planning and the write.
    """
    digest = hashlib.blake2b(digest_size=16)
    for row_id, role, message_uid, content in rows:
        payload = content if isinstance(content, str) else repr(content)
        digest.update(f"{int(row_id)}\x1f{role}\x1f{message_uid or ''}\x1f".encode("utf-8", "surrogatepass"))
        digest.update(hashlib.blake2b(payload.encode("utf-8", "surrogatepass"), digest_size=16).digest())
    return digest.hexdigest()


@dataclass
class RewindOutcome:
    prefix: list[dict[str, Any]]  # history to install: the warm prefix when ``warm_history`` was given, else durable
    live_view: dict[str, Any]  # canonical live projection of the rewound turn (prefill / retry source)
    live_text: str  # lossless retry text when ``require_retryable``, else the display flattening (prefill)
    rewound_count: int
    turns_undone: int


def _user_indices(messages: list[dict[str, Any]]) -> list[int]:
    from atlas.engine.agent.context_compressor import user_originated_turn_view
    return [i for i, m in enumerate(messages) if user_originated_turn_view(m) is not None]


def _comparison_content(message: dict[str, Any]) -> Any:
    """Project content the way the durable row stores it (flush projection, then the read-side sanitize) so a
    warm row and its durable twin compare equal."""
    from atlas.engine.agent.session_persistence import _durable_content
    from atlas.engine.state.atlas_state_messages import SessionMessagesMixin
    return SessionMessagesMixin._loaded_view_content(message.get("role"), _durable_content(message.get("content")))


class SessionRewindMixin:
    """``SessionDB`` mixin: soft-delete from one user turn onward, validated against the warm history."""

    def _rewind_active_rows(self, session_id: str) -> list[Any]:
        """Active rows in id order, with the identity/payload the coverage digest covers."""
        return self._read_all(
            "SELECT id, role, tool_call_id, tool_calls, message_uid, content "
            "FROM messages WHERE session_id = ? AND active = 1 ORDER BY id",
            (session_id,))

    def validate_rewind_coverage(self, session_id: str, user_ordinal: int) -> dict[str, Any]:
        """Read-only durable-coverage plan for a rewind (the checks ``rewind_user_turn`` makes first).

        Resolves the user turn on the SAME repaired projection the rewind addresses (a stored
        ``user;user`` run is one turn), names the target's durable row identity and the exact active-set
        digest, and validates the RETAINED prefix: a tool result whose call is not in it is an unknown
        gap (the installed prefix would replay a result with no request) and refuses the rewind; a call
        still open at the boundary is reported (a legitimately interrupted turn) but tolerated, exactly
        as the reader-side repair treats it. Raises :class:`RewindTargetUnavailableError` when the ordinal
        addresses no user-originated turn.
        """
        from atlas.engine.agent.context_compressor import user_originated_turn_view

        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must not be empty")
        durable = self.get_messages_as_conversation(
            session_id, include_row_ids=True, repair_alternation=True)
        user_indices = [index for index, message in enumerate(durable)
                        if user_originated_turn_view(message) is not None]
        ordinal = int(user_ordinal)
        if ordinal < 0:
            ordinal = max(len(user_indices) + ordinal, 0)
        if ordinal >= len(user_indices):
            raise RewindTargetUnavailableError("target user message is no longer in session history")
        target_index = user_indices[ordinal]
        target = durable[target_index]
        target_row_id = target.get("_row_id")
        if not isinstance(target_row_id, int):
            raise RewindCoverageError("rewind target has no durable row identity")

        rows = self._rewind_active_rows(session_id)
        active_by_id = {int(row["id"]): row for row in rows}
        if target_row_id not in active_by_id:
            raise RewindCoverageError("rewind target is not an active durable row")
        from atlas.engine.state.atlas_state_messages import _parse_tool_calls

        orphan_results: list[int] = []
        pending_alias: dict[str, tuple[int, int]] = {}
        aliases_by_call: dict[tuple[int, int], list[str]] = {}
        for row in rows:
            row_id = int(row["id"])
            if row_id >= target_row_id:
                break  # only the prefix the rewind RETAINS is validated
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
                    key = (row_id, index)
                    aliases = list(tool_occurrence_aliases(call))
                    aliases_by_call[key] = aliases
                    for alias in aliases:
                        pending_alias[alias] = key
                continue
            if role != "tool" or not row["tool_call_id"]:
                continue
            from atlas.engine.agent.transcript_repair import tool_occurrence_aliases
            matched = {pending_alias[alias] for alias in tool_occurrence_aliases(str(row["tool_call_id"]))
                       if alias in pending_alias}
            if not matched:
                orphan_results.append(row_id)
                continue
            for key in matched:
                for alias in aliases_by_call.pop(key, ()):
                    pending_alias.pop(alias, None)
        unpaired_calls = sorted({row_id for row_id, _index in pending_alias.values()})
        gaps = ["unknown_tool_result_gap"] if orphan_results else []
        live_view = user_originated_turn_view(target) or {}
        return {
            "session_id": session_id,
            "user_ordinal": ordinal,
            "user_turn_count": len(user_indices),
            "target_row_id": target_row_id,
            "target_message_uid": target.get("message_uid"),
            "target_content": live_view.get("content"),
            "durable_active_ids": [int(row["id"]) for row in rows],
            "durable_active_digest": durable_active_digest([
                (row["id"], row["role"], row["message_uid"], row["content"]) for row in rows]),
            "orphan_tool_result_ids": orphan_results,
            "unpaired_tool_call_ids": unpaired_calls,
            "gaps": gaps,
            "ok": not gaps,
        }

    def _append_rewind_event(self, session_id: str, plan: dict[str, Any], outcome: dict[str, Any]) -> None:
        """Append the rewind's ``messages.deactivated`` rebase event after the rows committed.

        The append-only projection treats the kind as a rebase marker (a rewind installs a shorter active
        prefix exactly like a compaction does), so a history derived from the event log sees the
        relocation instead of a silent shrink. Best-effort after the durable mutation: a failure is
        logged, never turned into a false "rewind failed" (the rows are already the authority).
        """
        deactivated = [row_id for row_id in plan["durable_active_ids"]
                       if row_id >= int(plan["target_row_id"])]
        if not deactivated:
            return
        try:
            self.append_session_event(session_id, "messages.deactivated", {
                "message_ids": deactivated,
                "reason": "rewind",
                "target_message_id": int(plan["target_row_id"]),
                "turns_undone": int(outcome.get("turns_undone") or 0),
                "rewound_count": int(outcome.get("rewound_count") or 0),
            })
        except Exception:  # noqa: BLE001 - the rows are durable; an event retry is a follow-up, not a failed undo
            logger.warning("rewind committed but its deactivation event was not appended", exc_info=True)

    def rewind_user_turn(
        self, session_id: str, user_ordinal: int, *, warm_history: Optional[list[dict[str, Any]]] = None,
        require_retryable: bool = False, require_composite: bool = False, adopt_row_ids: bool = False,
        validate_coverage: bool = True,
    ) -> RewindOutcome:
        """Rewind the active transcript to just before user turn ``user_ordinal`` (0 = oldest; negative counts
        back from the newest and clamps to the oldest, so ``-n`` is ``/undo n``). ``warm_history`` (CLI/TUI):
        the in-memory view must have the same user turns and the same live target text as the durable
        transcript, else ``RuntimeError`` and nothing changes; its (richer) prefix is what gets installed.
        ``require_retryable``: the live payload must be losslessly replayable as text (``ValueError`` from
        :func:`retryable_user_text` before any write). ``require_composite``: the target must be a compaction
        carrier. ``adopt_row_ids`` (TUI): copy durable ``_row_id`` identities onto the installed warm prefix so
        clients can address follow-ups by row; the CLI leaves its history shape alone. Out-of-range /
        wrong-shape targets raise :class:`RewindTargetUnavailableError`. ``validate_coverage`` (default on):
        the durable coverage plan (:meth:`validate_rewind_coverage`) runs first and a changed active set,
        a changed target payload or an unknown retained tool-result gap raises
        :class:`RewindCoverageError` with no write; a completed rewind appends its
        ``messages.deactivated`` event."""
        from atlas.engine.agent.context_compressor import (
            _DB_PERSISTED_MARKER, history_before_user_originated_turn, retryable_user_text,
            split_user_originated_turn, user_originated_turn_view)
        from atlas.engine.agent.message_content import flatten_message_text
        from atlas.engine.agent.message_metadata import MESSAGE_UID, message_uid_or_none
        from atlas.engine.agent.session_persistence import _is_ephemeral_scaffolding

        plan = self.validate_rewind_coverage(session_id, user_ordinal) if validate_coverage else None
        if plan is not None:
            if plan["gaps"]:
                raise RewindCoverageError(
                    "durable rewind coverage is incomplete: " + ", ".join(plan["gaps"]))
            user_ordinal = int(plan["user_ordinal"])
        expected_active_ids = self.get_active_message_ids(session_id)
        stored = self.get_messages_as_conversation(session_id, include_row_ids=True)
        # Live replay (the pre-request repair, a resume) merges a stored ``user;user`` pair — an ask whose turn
        # ended with no reply, then the next ask — into ONE turn while both rows stay stored. Address turns on
        # that same repaired projection or the warm history is a turn short of the transcript forever
        # (#115493); the merged turn keeps the first row's identity, so the rewind starts at that row.
        durable = self.get_messages_as_conversation(session_id, include_row_ids=True, repair_alternation=True)
        durable_user = _user_indices(durable)
        if user_ordinal < 0:
            user_ordinal = max(len(durable_user) + user_ordinal, 0)
        if user_ordinal >= len(durable_user):
            raise RewindTargetUnavailableError("target user message is no longer in session history")
        target_index = durable_user[user_ordinal]
        target = durable[target_index]
        durable_prefix, live_view = history_before_user_originated_turn(durable, target_index)
        scaffold, _ = split_user_originated_turn(target)
        if require_composite and scaffold is None:
            raise RewindTargetUnavailableError("target user message is not a compaction carrier")

        prefix = durable_prefix
        if warm_history is not None:
            warm = [m for m in warm_history if not _is_ephemeral_scaffolding(m)]
            warm_user = _user_indices(warm)
            if len(warm_user) != len(durable_user):
                raise RewindCoverageError(_HISTORY_CHANGED)
            prefix, warm_live_view = history_before_user_originated_turn(warm, warm_user[user_ordinal])
            if _comparison_content(live_view) != _comparison_content(warm_live_view):
                raise RewindCoverageError(_HISTORY_CHANGED)
        # Retry re-sends the stored bytes: ``"".join`` of the text parts, never the "\n"-joined display
        # flattening (wire bytes == stored bytes; ``"ab"`` must not come back as ``"a\nb"``).
        live_text = retryable_user_text(live_view.get("content")) if require_retryable else None
        target_row_id = target.get("_row_id")
        if not isinstance(target_row_id, int):
            raise RewindCoverageError("rewind target has no durable row identity")
        # The in-txn payload pin compares against the STORED row, which for a merged turn holds only the
        # first ask, never the merged text the live views carry.
        stored_view = next(
            (user_originated_turn_view(m) for m in stored if m.get("_row_id") == target_row_id), None)
        if stored_view is None:
            raise RewindCoverageError(_HISTORY_CHANGED)
        if plan is not None:
            # TOCTOU close-out: the plan's active-set digest must still describe the durable transcript an
            # instant before the write. The in-txn ``expected_active_ids`` pin then fences the rest.
            current = self._rewind_active_rows(session_id)
            if durable_active_digest([
                (row["id"], row["role"], row["message_uid"], row["content"]) for row in current
            ]) != plan["durable_active_digest"]:
                raise RewindCoverageError(_HISTORY_CHANGED)
        try:
            result = self.rewind_to_message(
                session_id, target_row_id, preserve_compaction_handoff=scaffold is not None,
                expected_active_ids=expected_active_ids, expected_target_content=stored_view.get("content"))
        except ValueError as exc:  # target vanished / changed role under us: same class of failure as out-of-range
            raise RewindTargetUnavailableError(str(exc)) from exc
        if scaffold is not None:
            replacement_id = result.get("replacement_message_id")
            if not isinstance(replacement_id, int) or not durable_prefix:
                raise RuntimeError("rewind did not retain its compaction handoff")
            # The installed scaffold IS the replacement row: carry its identity, not just its row id.
            durable_prefix[-1].update({"_row_id": replacement_id, _DB_PERSISTED_MARKER: True})
            if replacement_uid := result.get("replacement_message_uid"):
                durable_prefix[-1][MESSAGE_UID] = replacement_uid
            prefix[-1] = durable_prefix[-1]
        if adopt_row_ids and prefix is not durable_prefix and len(prefix) == len(durable_prefix) and all(
            warm.get("role") == durable_message.get("role")
            and bool(warm.get("display_kind")) == bool(durable_message.get("display_kind"))
            and _comparison_content(warm) == _comparison_content(durable_message)
            for warm, durable_message in zip(prefix, durable_prefix)
        ):
            # Clients address follow-ups by durable row id: keep the richer warm content, adopt the identities.
            for warm, durable_message in zip(prefix, durable_prefix):
                if isinstance(row_id := durable_message.get("_row_id"), int):
                    warm["_row_id"] = row_id
                if uid := message_uid_or_none(durable_message):
                    warm[MESSAGE_UID] = uid
        turns_undone = len(durable_user) - user_ordinal
        # Event causality: the append-only projection learns the rows it no longer sees as live. The rows
        # are already authoritative, so a failure here is logged, never reported as a failed rewind.
        self._append_rewind_event(
            session_id,
            plan or {"durable_active_ids": expected_active_ids, "target_row_id": target_row_id},
            {"turns_undone": turns_undone, "rewound_count": int(result.get("rewound_count", 0))})
        return RewindOutcome(
            prefix=prefix, live_view=live_view,
            live_text=live_text if live_text is not None else flatten_message_text(live_view.get("content")),
            rewound_count=int(result.get("rewound_count", 0)), turns_undone=turns_undone)

