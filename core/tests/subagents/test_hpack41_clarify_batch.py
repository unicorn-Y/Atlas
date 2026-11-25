"""HPACK-41: clarify_batch schema, collector and settlement semantics.

The wait probes below use a real ``threading.Event`` (through the collector) and
real worker threads: no mocks, no sleep-based polling in the implementation.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from atlas.tools.clarify_batch import (
    MAX_CHOICE_CHARS,
    MAX_CHOICES,
    MAX_QUESTIONS,
    RECOMMENDED_LABEL,
    ClarifyBatchCollector,
    build_tool_schema,
    clarify_batch,
    handle_tool_call,
    mark_recommended,
    normalize_questions,
    settle_batch,
    strip_recommended,
)

pytestmark = pytest.mark.unit


def _error_of(raw: str) -> str:
    payload = json.loads(raw)
    assert isinstance(payload, dict) and "error" in payload, payload
    return str(payload["error"])


def test_normalize_questions_decorates_first_choice_and_fixes_qids() -> None:
    normalized, error = normalize_questions(
        [
            {"question": "部署到哪个环境？", "choices": ["staging", "prod"]},
            {"question": "补充说明？", "multi_select": True},
        ]
    )
    assert error is None
    assert normalized is not None
    assert [entry["qid"] for entry in normalized] == ["q0", "q1"]
    assert normalized[0]["choices"] == [f"staging {RECOMMENDED_LABEL}", "prod"]
    assert normalized[0]["choices_offered"] == ["staging", "prod"]
    assert normalized[0]["multi_select"] is False
    assert normalized[1]["choices"] is None
    # multi_select without choices is an open-ended question, not a multi-select card
    assert normalized[1]["multi_select"] is False


def test_recommended_helpers_are_idempotent_and_strip_answers() -> None:
    once = mark_recommended(["A", "B"])
    twice = mark_recommended(list(once))
    assert once == twice == [f"A {RECOMMENDED_LABEL}", "B"]
    assert strip_recommended(f"A {RECOMMENDED_LABEL}") == "A"
    assert strip_recommended("solo") == "solo"
    # a lone choice has nothing to prefer it over
    assert mark_recommended(["only"]) == ["only"]


@pytest.mark.parametrize(
    ("questions", "expected_fragment"),
    [
        ([], "非空数组"),
        ("not-a-list", "非空数组"),
        ([{"question": "q"} for _ in range(MAX_QUESTIONS + 1)], f"最多支持 {MAX_QUESTIONS}"),
        ([1], "questions[0] 必须是对象"),
        ([{"question": "   "}], "questions[0].question 不能为空"),
        ([{"question": "q", "choices": "A"}], "questions[0].choices 必须是字符串数组"),
        ([{"question": "q", "choices": [1, 2]}], "questions[0].choices 必须是字符串数组"),
        ([{"question": "q", "choices": []}], "questions[0].choices 不能是空数组"),
        (
            [{"question": "q", "choices": [f"A{i}" for i in range(MAX_CHOICES + 1)]}],
            f"questions[0].choices 最多 {MAX_CHOICES}",
        ),
        (
            [{"question": "q", "choices": ["x" * (MAX_CHOICE_CHARS + 1)]}],
            f"questions[0].choices[0] 长度为 {MAX_CHOICE_CHARS + 1} 个字符",
        ),
        ([{"question": "q", "choices": ["  ", "\t"]}], "全部为空"),
    ],
)
def test_normalize_questions_rejects_with_precise_paths(
    questions: object, expected_fragment: str
) -> None:
    normalized, error = normalize_questions(questions)
    assert normalized is None
    assert error is not None
    assert expected_fragment in error


def test_collector_accepts_normalized_questions_without_doubling_label() -> None:
    normalized, error = normalize_questions(
        [{"question": "Q0", "choices": ["A", "B"]}]
    )
    assert error is None
    collector = ClarifyBatchCollector(normalized, timeout_s=2.0)
    assert collector.submit("q0", f"A {RECOMMENDED_LABEL}") is True
    result = collector.wait()
    assert result["responses"][0]["choices_offered"] == ["A", "B"]
    assert result["responses"][0]["user_response"] == "A"


def test_collector_event_wait_times_out_and_preserves_answers() -> None:
    collector = ClarifyBatchCollector(
        [{"question": "Q0"}, {"question": "Q1", "choices": ["A", "B"]}], timeout_s=0.2
    )
    assert collector.submit("q0", "先答这个")
    started = time.monotonic()
    result = collector.wait()
    elapsed = time.monotonic() - started
    # Event.wait(timeout) really waited roughly the configured window.
    assert 0.15 <= elapsed < 3.0
    assert result["outcome"] == "timed_out"
    assert "notice" in result and "超时" in result["notice"]
    assert result["responses"][0] == {
        "question": "Q0",
        "choices_offered": None,
        "status": "answered",
        "user_response": "先答这个",
    }
    assert result["responses"][1]["status"] == "unanswered"
    assert result["responses"][1]["user_response"] is None


def test_collector_real_thread_submit_unblocks_the_waiter() -> None:
    collector = ClarifyBatchCollector(
        [{"question": "Q0", "choices": ["A", "B"]}, {"question": "Q1"}], timeout_s=5.0
    )
    observed: dict[str, object] = {}

    def answer_from_surface() -> None:
        time.sleep(0.15)  # the surface is slower than the waiting agent thread
        observed["first"] = collector.submit("q0", f"A {RECOMMENDED_LABEL}")
        observed["second"] = collector.submit("q1", "补充答案")

    worker = threading.Thread(target=answer_from_surface, name="clarify-surface")
    worker.start()
    result = collector.wait()  # blocks on the collector's Event, not a sleep loop
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert observed == {"first": True, "second": True}
    assert result["outcome"] == "submitted"
    assert result["responses"][0]["status"] == "answered"
    assert result["responses"][0]["user_response"] == "A"  # label stripped
    assert result["responses"][1]["user_response"] == "补充答案"
    assert collector.outcome == "submitted"
    assert collector.cancel() is False  # a submitted batch cannot be cancelled
    assert json.loads(collector.to_json()) == result


def test_collector_first_writer_wins_and_unknown_qid_raises() -> None:
    collector = ClarifyBatchCollector([{"question": "Q0"}], timeout_s=2.0)
    assert collector.submit("q0", "first") is True
    assert collector.submit("q0", "second") is False
    with pytest.raises(ValueError, match="未知的问题编号"):
        collector.submit("q9", "x")
    assert collector.snapshot_answers() == {"q0": "first"}
    assert collector.wait()["responses"][0]["user_response"] == "first"


def test_collector_cancel_settles_and_rejects_late_answers() -> None:
    collector = ClarifyBatchCollector([{"question": "Q0"}], timeout_s=5.0)
    assert collector.cancel() is True
    assert collector.cancel() is False
    assert collector.submit("q0", "late") is False
    result = collector.wait()
    assert result["outcome"] == "cancelled"
    assert "取消" in result["notice"]


def test_collector_results_before_wait_finalize_as_timed_out_and_empty_is_skipped() -> None:
    pending = ClarifyBatchCollector([{"question": "Q0"}], timeout_s=5.0)
    unfinished = pending.results()
    assert unfinished["outcome"] == "timed_out"
    assert unfinished["responses"][0]["status"] == "unanswered"

    collector = ClarifyBatchCollector(
        [{"question": "Q0"}, {"question": "Q1"}], timeout_s=5.0
    )
    assert collector.submit("q0", "")
    assert collector.submit("q1", "real")
    result = collector.wait()
    assert result["outcome"] == "submitted"
    assert result["responses"][0]["status"] == "skipped"
    assert result["responses"][1]["status"] == "answered"


def test_settle_batch_frame_overrides_locks_and_normalizes_outcome() -> None:
    settled = settle_batch(
        {"q0": "locked"},
        {"answers": {"q0": "frame", "q1": "frame-only"}, "outcome": "not-an-outcome"},
    )
    assert settled["answers"] == {"q0": "frame", "q1": "frame-only"}
    assert settled["outcome"] == "submitted"

    timed_out = settle_batch({"q0": "kept"}, ended="timed_out")
    assert timed_out == {"answers": {"q0": "kept"}, "outcome": "timed_out"}

    unknown_ended = settle_batch({"q0": "kept"}, ended="weird")
    assert unknown_ended["outcome"] == "cancelled"

    empty_frame = settle_batch({"q0": "kept"}, {})
    assert empty_frame == {"answers": {"q0": "kept"}, "outcome": "cancelled"}


def test_clarify_batch_two_arg_callback_locks_then_frame_wins() -> None:
    observed: dict[str, object] = {}

    def surface(questions, collector):
        observed["qids"] = [entry["qid"] for entry in questions]
        assert collector.submit("q0", "旧答案") is True
        return {
            "answers": {"q0": "新答案", "q1": ["x", "y"]},
            "outcome": "bogus-outcome",
            "notice": "回调说明了原因",
        }

    raw = clarify_batch(
        [
            {"question": "Q0", "choices": ["旧答案", "新答案"]},
            {"question": "Q1", "choices": ["x", "y"], "multi_select": True},
        ],
        surface,
        timeout_s=5.0,
    )
    result = json.loads(raw)
    assert observed["qids"] == ["q0", "q1"]
    assert result["outcome"] == "submitted"
    assert result["responses"][0]["choices_offered"] == ["旧答案", "新答案"]
    assert result["responses"][0]["user_response"] == "新答案"
    assert result["responses"][1]["user_response"] == ["x", "y"]
    assert result["notice"] == "回调说明了原因"


def test_clarify_batch_one_arg_callback_uses_only_the_frame() -> None:
    def surface(questions):
        assert questions[0]["choices"][0].endswith(RECOMMENDED_LABEL)
        return {"answers": {"q0": f"staging {RECOMMENDED_LABEL}"}, "outcome": "submitted"}

    result = json.loads(
        clarify_batch([{"question": "环境？", "choices": ["staging", "prod"]}], surface)
    )
    assert result["outcome"] == "submitted"
    assert result["responses"][0]["user_response"] == "staging"


def test_clarify_batch_callback_driven_timeout_is_reported() -> None:
    def surface(_questions, collector):
        collector.wait(0.05)  # real Event timeout inside the surface
        return collector.results()

    result = json.loads(clarify_batch([{"question": "Q0"}], surface, timeout_s=5.0))
    assert result["outcome"] == "timed_out"
    assert "超时" in result["notice"]


def test_clarify_batch_returns_tool_errors_instead_of_raising() -> None:
    called: list[object] = []

    def never_called(questions):
        called.append(questions)
        return {}

    invalid = clarify_batch([{"question": ""}], never_called)
    assert "questions[0].question" in _error_of(invalid)
    assert called == []

    unavailable = clarify_batch([{"question": "Q0"}])
    assert "没有可用的 clarify_batch" in _error_of(unavailable)

    def broken(_questions):
        raise RuntimeError("surface down")

    failed = clarify_batch([{"question": "Q0"}], broken)
    assert "获取用户输入失败" in _error_of(failed)

    wrong_shape = clarify_batch([{"question": "Q0"}], lambda _q: "not-a-dict")
    assert "必须返回对象" in _error_of(wrong_shape)

    bad_timeout = clarify_batch([{"question": "Q0"}], lambda _q: {}, timeout_s="soon")
    assert "timeout_s 必须是数字" in _error_of(bad_timeout)


def test_build_tool_schema_and_handle_tool_call() -> None:
    schema = build_tool_schema()
    assert schema["name"] == "clarify_batch"
    questions = schema["parameters"]["properties"]["questions"]
    assert questions["minItems"] == 1 and questions["maxItems"] == MAX_QUESTIONS
    assert questions["items"]["properties"]["choices"]["maxItems"] == MAX_CHOICES
    assert json.loads(json.dumps(schema)) == schema  # JSON-ready

    def surface(_questions, collector):
        collector.submit("q0", "A")
        return {}

    raw = handle_tool_call(
        {"questions": [{"question": "Q0", "choices": ["A", "B"]}], "timeout_s": 2},
        surface,
    )
    result = json.loads(raw)
    assert result["outcome"] == "submitted"
    assert result["responses"][0]["user_response"] == "A"

    assert "参数必须是对象" in _error_of(handle_tool_call("nope", surface))
