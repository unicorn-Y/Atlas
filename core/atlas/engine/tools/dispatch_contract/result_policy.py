"""Result semantics for tool post-execute and output-contract stages.

Keep result classification independent from tool implementation and transport:
native calls and PTC subcalls must reach the same decision for the same result.
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Any


class DispatchResultKind(str, Enum):
    """Whether a dispatch result may enter success-only policy stages."""

    SUCCESS = "success"
    FAILURE = "failure"
    IN_PROGRESS = "in_progress"


_SUCCESS_OUTCOMES = frozenset({"completed", "cancelled"})
_IN_PROGRESS_OUTCOMES = frozenset({"running", "waiting", "pending", "queued", "started", "backgrounded"})


def _result_record(output: Any) -> dict[str, Any] | None:
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (TypeError, ValueError):
            return None
    return output if isinstance(output, dict) else None


def classify_dispatch_result(output: Any) -> DispatchResultKind:
    """Classify the canonical tool output consistently across executor modes.

    An absent outcome preserves legacy result compatibility. If present, only
    the known terminal success outcomes are accepted. This catches failure
    envelopes that carry ``outcome='failed'`` without an ``is_error`` flag.
    """
    record = _result_record(output)
    if record is None:
        return DispatchResultKind.SUCCESS
    if record.get("is_error") or record.get("error") or record.get("success") is False:
        return DispatchResultKind.FAILURE
    outcome = record.get("outcome")
    if isinstance(outcome, str) and outcome in _IN_PROGRESS_OUTCOMES:
        return DispatchResultKind.IN_PROGRESS
    if outcome is not None and (not isinstance(outcome, str) or outcome not in _SUCCESS_OUTCOMES):
        return DispatchResultKind.FAILURE
    return DispatchResultKind.SUCCESS


def may_replace_result(output: Any) -> bool:
    """Whether post-execute/result policy may replace the dispatched value.

    Failure results remain authoritative. Success output may be projected or
    transformed, then must pass the output contract before it is returned.
    """
    return classify_dispatch_result(output) is DispatchResultKind.SUCCESS
