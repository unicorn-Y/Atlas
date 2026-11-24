from atlas.engine.tools.dispatch_contract import (
    DispatchResultKind,
    classify_dispatch_result,
    may_replace_result,
)


def test_dispatch_contract_routes_failed_outcomes_away_from_success_hooks() -> None:
    for output in (
        {"outcome": "failed", "content": "tool error"},
        {"outcome": "denied"},
        {"outcome": ["completed"]},
        {"is_error": True},
        {"error": {"code": "tool_error"}},
        {"success": False},
        '{"outcome":"failed"}',
    ):
        assert classify_dispatch_result(output) is DispatchResultKind.FAILURE
        assert not may_replace_result(output)


def test_dispatch_contract_accepts_legacy_and_known_success_results() -> None:
    for output in (
        "plain legacy output",
        {"content": "ok"},
        {"outcome": "completed", "content": "ok"},
        {"outcome": "cancelled", "content": "cancelled by user"},
    ):
        assert classify_dispatch_result(output) is DispatchResultKind.SUCCESS
        assert may_replace_result(output)


def test_malformed_json_string_remains_legacy_output() -> None:
    assert classify_dispatch_result("{not json") is DispatchResultKind.SUCCESS

def test_in_progress_work_keeps_its_handle_and_does_not_trigger_failure_policy() -> None:
    output = {"outcome": "running", "data": {"execution_id": "process-1"}}
    assert classify_dispatch_result(output) is DispatchResultKind.IN_PROGRESS
    assert not may_replace_result(output)
