"""Batch clarify: ask 1-5 structured questions and settle one JSON result.

This is the Atlas clarify schema plus the shared batch settlement rule. There
is no UI and no network here: a surface (a CLI, the app-server bridge, a
channel adapter) injects a callback, or drives
:class:`ClarifyBatchCollector` directly from its own answer-delivery path.

Public API:

* :func:`normalize_questions` / :func:`mark_recommended` / :func:`strip_recommended`
* :class:`ClarifyBatchCollector` - thread-safe locks, one Event, bounded wait
* :func:`settle_batch` - the one rule every surface uses to turn per-question
  locks plus a closing frame into ``{answers, outcome}``
* :func:`clarify_batch` - the tool entry point returning a JSON string
* :func:`build_tool_schema` / :func:`handle_tool_call` - OpenAI tool wiring

Wire ids are positional (``q0``..``q4``) so an answer maps back to its question
without trusting surface-specific keys. The first choice is decorated with
``(Recommended)`` in ``choices``; ``choices_offered`` stays raw and answers are
stripped before they are reported.
"""

from __future__ import annotations

import inspect
import json
import threading
from collections.abc import Callable
from typing import Any

MAX_QUESTIONS = 5
MAX_CHOICES = 4
MAX_CHOICE_CHARS = 8000
RECOMMENDED_LABEL = "(Recommended)"
DEFAULT_TIMEOUT_S = 90.0

OUTCOMES = ("submitted", "timed_out", "cancelled")

_UNAVAILABLE = "当前执行环境没有可用的 clarify_batch 用户交互回调。"
_SHAPE = (
    'questions 必须是 1-5 项数组，每项形如 '
    '{"question": "...", "choices": ["..."], "multi_select": false}；'
    "单个问题也必须用单元素数组。"
)


def _tool_error(message: str, **extra: Any) -> str:
    """Atlas tool-error JSON (bounded); never raises for a user-visible problem."""
    try:
        from atlas.engine.tools.registry import tool_error
    except Exception:  # noqa: BLE001 - registry import is expected to exist
        return json.dumps({"error": str(message)[:4000], **extra}, ensure_ascii=False)
    return tool_error(str(message), **extra)


def mark_recommended(choices: list[str]) -> list[str]:
    """Suffix the first choice with ``(Recommended)``; idempotent.

    A lone choice is left bare: there is nothing to prefer it over.
    """
    if not choices:
        return choices
    first = str(choices[0]).strip()
    if len(choices) < 2 or first != strip_recommended(first):
        return [str(choice) for choice in choices]
    return [f"{first} {RECOMMENDED_LABEL}", *[str(choice) for choice in choices[1:]]]


def strip_recommended(text: Any) -> str:
    """Remove the presentation label so it never leaks into ``user_response``."""
    stripped = str(text).strip()
    if stripped.casefold().endswith(RECOMMENDED_LABEL.casefold()):
        return stripped[: -len(RECOMMENDED_LABEL)].strip()
    return stripped


def _clean_answer(raw: Any, multi: bool) -> Any:
    """Strip presentation from one locked answer.

    A multi-select answer may be a list, a JSON array string, or a single typed
    ("Other") answer. Blank entries are dropped; a single-select answer is just
    the label without its recommendation suffix.
    """
    if not multi:
        return strip_recommended(raw) if raw is not None else None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        raw = parsed if isinstance(parsed, list) else [raw]
    if raw is None:
        return None
    return [strip_recommended(item) for item in raw if str(item).strip()]


def normalize_questions(questions: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate *questions* into normal form, or return a precise Chinese error.

    Every normalized entry carries::

        {"qid": "q0", "question": "...", "choices": [...decorated],
         "choices_offered": [...raw], "multi_select": bool}

    Empty arrays, all-blank choices, more than :data:`MAX_CHOICES` entries and
    over-long choices are rejected with ``questions[i]...`` paths.
    """
    if not isinstance(questions, list) or not questions:
        return None, f"questions 必须是 1-{MAX_QUESTIONS} 项的非空数组。{_SHAPE}"
    if len(questions) > MAX_QUESTIONS:
        return None, f"questions 最多支持 {MAX_QUESTIONS} 项，收到 {len(questions)} 项。"
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(questions):
        if not isinstance(item, dict):
            return None, f"questions[{index}] 必须是对象。{_SHAPE}"
        text = str(item.get("question") or "").strip()
        if not text:
            return None, f"questions[{index}].question 不能为空。"
        choices = item.get("choices")
        offered = item.get("choices_offered")
        if (
            isinstance(choices, list)
            and isinstance(offered, list)
            and len(offered) == len(choices)
            and all(isinstance(choice, str) for choice in choices)
            and all(isinstance(choice, str) for choice in offered)
            and item.get("qid") == f"q{index}"
        ):
            # Already in normalized form: keep the raw choices view undecorated.
            choices = offered
        if choices is not None:
            if not isinstance(choices, list) or not all(
                isinstance(choice, str) for choice in choices
            ):
                return None, f"questions[{index}].choices 必须是字符串数组。"
            if not choices:
                return None, (
                    f"questions[{index}].choices 不能是空数组；"
                    "如需开放式提问，请省略 choices。"
                )
            if len(choices) > MAX_CHOICES:
                return None, (
                    f"questions[{index}].choices 最多 {MAX_CHOICES} 项，"
                    f"收到 {len(choices)} 项。"
                )
            for position, choice in enumerate(choices):
                if len(choice.strip()) > MAX_CHOICE_CHARS:
                    return None, (
                        f"questions[{index}].choices[{position}] 长度为 "
                        f"{len(choice.strip())} 个字符，上限为 {MAX_CHOICE_CHARS}；"
                        "请把细节移到问题文本中并重新发送。"
                    )
            cleaned = [choice.strip() for choice in choices if choice.strip()]
            if not cleaned:
                return None, (
                    f"questions[{index}].choices 有 {len(choices)} 项，但全部为空。"
                    "请提供真实选项，或省略 choices 进行开放式提问。"
                )
            choices = cleaned
        normalized.append(
            {
                "qid": f"q{index}",
                "question": text,
                "choices": mark_recommended(list(choices)) if choices else None,
                "choices_offered": list(choices) if choices else None,
                "multi_select": bool(item.get("multi_select")) and bool(choices),
            }
        )
    return normalized, None


def _response_status(qid: str, answers: dict[str, Any], multi: bool) -> tuple[str, Any]:
    """``(answered|skipped|unanswered, value)`` for one question."""
    raw = answers.get(qid)
    cleaned = _clean_answer(raw, multi) if raw not in (None, "") else None
    if cleaned:
        return "answered", cleaned
    return ("skipped" if qid in answers else "unanswered"), None


def _render_responses(
    normalized: list[dict[str, Any]], answers: dict[str, Any]
) -> list[dict[str, Any]]:
    responses = []
    for entry in normalized:
        status, value = _response_status(entry["qid"], answers, entry["multi_select"])
        responses.append(
            {
                "question": entry["question"],
                "choices_offered": entry["choices_offered"],
                "status": status,
                "user_response": value,
            }
        )
    return responses


def settle_batch(
    locked: dict[str, Any],
    frame_result: dict[str, Any] | None = None,
    *,
    ended: str | None = None,
) -> dict[str, Any]:
    """The one batch-settlement rule shared by every Atlas clarify surface.

    * *ended* (``timed_out``/``cancelled``) means the wait finished without a
      frame; the locks stand.
    * Otherwise a frame (a dict with an ``answers`` dict) lays its answers over
      the locks per question. A frame outcome that is a known :data:`OUTCOMES`
      value wins (a classic CLI can report ``timed_out``); anything else is
      normalized to ``submitted``.
    * Anything else (``{}``, ``None``, an error frame) is a cancel-all: locks
      kept, outcome ``cancelled``.
    """
    locks = dict(locked or {})
    if ended is not None:
        return {"answers": locks, "outcome": ended if ended in OUTCOMES else "cancelled"}
    if isinstance(frame_result, dict) and isinstance(frame_result.get("answers"), dict):
        outcome = frame_result.get("outcome")
        return {
            **frame_result,
            "answers": {**locks, **frame_result["answers"]},
            "outcome": outcome if outcome in OUTCOMES else "submitted",
        }
    return {"answers": locks, "outcome": "cancelled"}


def _coerce_timeout(value: Any) -> float:
    """Seconds; ``<= 0`` means unlimited. ``None`` selects the default."""
    if value is None:
        return DEFAULT_TIMEOUT_S
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout_s 必须是数字（单位：秒）；0 或负数表示不设超时。")
    return float(value)


class ClarifyBatchCollector:
    """Thread-safe per-question locks for one clarify batch.

    A surface calls :meth:`submit` from its answer-delivery path; the agent
    thread blocks in :meth:`wait` on a ``threading.Event`` (never a sleep poll).
    The first writer per question wins; the batch settles ``submitted`` once
    every question has a lock, ``cancelled`` through :meth:`cancel`, or
    ``timed_out`` when the Event wait expires. Answers already received are
    always preserved in the result.
    """

    def __init__(self, questions: Any, timeout_s: Any = None):
        normalized, error = normalize_questions(questions)
        if error:
            raise ValueError(error)
        self._questions: list[dict[str, Any]] = normalized  # type: ignore[assignment]
        self._qids: tuple[str, ...] = tuple(entry["qid"] for entry in self._questions)
        self._timeout_s = _coerce_timeout(timeout_s)
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._answers: dict[str, Any] = {}
        self._outcome = "pending"
        self._notice: str | None = None

    @property
    def questions(self) -> tuple[dict[str, Any], ...]:
        """A copy of the normalized questions (safe against caller mutation)."""
        return tuple(dict(entry) for entry in self._questions)

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    @property
    def outcome(self) -> str:
        with self._lock:
            return self._outcome

    @property
    def notice(self) -> str | None:
        with self._lock:
            return self._notice

    def submit(self, qid: str, answer: Any) -> bool:
        """Lock one answer; ``False`` when the question was already answered or
        the batch already settled. An unknown ``qid`` raises ``ValueError``."""
        qid = str(qid)
        with self._lock:
            if qid not in self._qids:
                raise ValueError(
                    f"未知的问题编号：{qid}；本批次可用编号为 {'、'.join(self._qids)}。"
                )
            if self._outcome != "pending" or qid in self._answers:
                return False
            self._answers[qid] = answer
            if all(known in self._answers for known in self._qids):
                self._outcome = "submitted"
                self._event.set()
            return True

    def cancel(self) -> bool:
        """Cancel the batch unless it already settled; ``True`` when it did now."""
        with self._lock:
            if self._outcome != "pending":
                return False
            self._outcome = "cancelled"
            self._notice = "本次批量澄清已被取消。"
            self._event.set()
            return True

    def wait(self, timeout_s: Any = None) -> dict[str, Any]:
        """Block on the Event until every question is locked, the batch is
        cancelled, or the timeout expires; returns :meth:`results`."""
        timeout = self._timeout_s if timeout_s is None else _coerce_timeout(timeout_s)
        with self._lock:
            settled = self._outcome != "pending"
        if not settled:
            if timeout <= 0:
                self._event.wait()
            else:
                self._event.wait(timeout)
            with self._lock:
                if self._outcome == "pending":
                    self._outcome = "timed_out"
                    self._notice = (
                        f"等待用户回答已超时（{timeout:g} 秒）；已保留超时前收到的答案。"
                    )
                    self._event.set()
        return self.results()

    def snapshot_answers(self) -> dict[str, Any]:
        """Raw locked answers by qid (used by the settle rule)."""
        with self._lock:
            return dict(self._answers)

    def results(self) -> dict[str, Any]:
        """JSON-ready settled view: responses in question order plus outcome.

        A caller that reads results before the wait finished finalizes the batch
        as ``timed_out``; partial answers are preserved. Use
        :meth:`snapshot_answers` to inspect progress without settling.
        """
        with self._lock:
            if self._outcome == "pending":
                self._outcome = "timed_out"
                self._notice = self._notice or "批次尚未收集到全部答案；查询结果视为等待超时。"
                self._event.set()
            outcome = self._outcome
            notice = self._notice
            answers = dict(self._answers)
        result: dict[str, Any] = {
            "responses": _render_responses(self._questions, answers),
            "outcome": outcome,
        }
        if notice:
            result["notice"] = notice
        return result

    def to_json(self) -> str:
        return json.dumps(self.results(), ensure_ascii=False)


def _invoke_callback(
    callback: Callable[..., Any],
    normalized: list[dict[str, Any]],
    collector: ClarifyBatchCollector,
) -> Any:
    """Call the surface callback with the normalized questions.

    A second positional parameter, when the callback declares one, receives the
    collector so an async surface can lock answers progressively. Callbacks that
    only accept the question list stay compatible.
    """
    try:
        parameters = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        return callback(normalized)
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
    ]
    varargs = any(parameter.kind is parameter.VAR_POSITIONAL for parameter in parameters)
    if varargs or len(positional) >= 2:
        return callback(normalized, collector)
    return callback(normalized)


def clarify_batch(
    questions: Any,
    callback: Callable[..., Any] | None = None,
    timeout_s: Any = None,
) -> str:
    """Ask 1-5 questions in one call and return the settled result as JSON.

    ``callback`` receives the normalized question list (and the collector when
    it declares a second parameter) and returns
    ``{"answers": {qid: raw}, "outcome": ..., "notice"?: ...}``. A missing
    callback, invalid questions and surface failures are returned as tool errors
    (never raised into the agent loop).
    """
    normalized, error = normalize_questions(questions)
    if error:
        return _tool_error(error)
    if callback is None:
        return _tool_error(_UNAVAILABLE)
    try:
        collector = ClarifyBatchCollector(questions, timeout_s=timeout_s)
    except ValueError as exc:
        return _tool_error(str(exc))
    try:
        reply = _invoke_callback(callback, normalized, collector)
    except Exception as exc:  # noqa: BLE001 - a surface fault must not crash the tool
        return _tool_error(f"获取用户输入失败：{exc}")
    if reply is None:
        reply = {}
    if not isinstance(reply, dict):
        return _tool_error(
            "澄清回调必须返回对象："
            '{"answers": {qid: answer}, '
            '"outcome": "submitted|timed_out|cancelled", "notice"?: "..."}。'
        )

    locked = collector.snapshot_answers()
    collector_outcome = collector.outcome
    notice = reply.get("notice")
    frame: dict[str, Any] | None = reply
    ended: str | None = None
    has_frame_answers = isinstance(reply.get("answers"), dict) and bool(reply["answers"])
    if not has_frame_answers and collector_outcome == "submitted":
        frame = {**reply, "answers": locked, "outcome": reply.get("outcome") or "submitted"}
    elif not has_frame_answers and collector_outcome in ("timed_out", "cancelled"):
        ended = collector_outcome
        frame = None
    settled = settle_batch(locked, frame, ended=ended)
    if notice is None and ended is not None:
        notice = collector.notice
    result: dict[str, Any] = {
        "responses": _render_responses(normalized, settled["answers"]),
        "outcome": settled["outcome"],
    }
    if notice:
        result["notice"] = str(notice)
    return json.dumps(result, ensure_ascii=False)


def build_tool_schema() -> dict[str, Any]:
    """The OpenAI tool schema for ``clarify_batch``."""
    return {
        "name": "clarify_batch",
        "description": (
            "向用户提出 1-5 个结构化问题并获得回答。多个相互独立的问题应放在一次调用里"
            "（一张表单优于连续多次提问）；如果某个答案会改变另一个问题，请分开询问。"
            "每个问题可为单选（最多 4 个 choices，把推荐选项放在第一位，界面会标记 "
            "'(Recommended)' 并自动追加 'Other' 自由输入）、多选（multi_select=true）"
            "或开放式（省略 choices）。选项只能放在 choices 中，不要写进问题文本。"
            "结果按问题顺序返回 responses，outcome 为 submitted/timed_out/cancelled；"
            "超时或取消时已收到的回答仍会保留，notice 说明原因。低风险问题请自行决定，"
            "不要用它确认危险命令。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_QUESTIONS,
                    "description": (
                        "问题列表。每项：question（问题文本，不含选项）、可选 choices"
                        "（推荐项在前）、可选 multi_select。回答按问题顺序回传并回显问题文本。"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "choices": {
                                "type": "array",
                                "items": {"type": "string"},
                                "maxItems": MAX_CHOICES,
                            },
                            "multi_select": {"type": "boolean"},
                        },
                        "required": ["question"],
                    },
                },
            },
            "required": ["questions"],
        },
    }


def handle_tool_call(
    args: Any, callback: Callable[..., Any] | None = None
) -> str:
    """Tool table entry point: parse ``args`` and run one batch."""
    if not isinstance(args, dict):
        return _tool_error("clarify_batch 的参数必须是对象。")
    return clarify_batch(
        args.get("questions"), callback=callback, timeout_s=args.get("timeout_s")
    )


__all__ = [
    "ClarifyBatchCollector",
    "DEFAULT_TIMEOUT_S",
    "MAX_CHOICES",
    "MAX_CHOICE_CHARS",
    "MAX_QUESTIONS",
    "OUTCOMES",
    "RECOMMENDED_LABEL",
    "build_tool_schema",
    "clarify_batch",
    "handle_tool_call",
    "mark_recommended",
    "normalize_questions",
    "settle_batch",
    "strip_recommended",
]
