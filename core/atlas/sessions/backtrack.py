"""对话回退（backtrack）与交接（handoff）。

回退复用 :func:`atlas.engine.session_sync.rewind_user_turn`，交接复用
:func:`atlas.engine.session_sync.fork_session_through_turn`；本模块从不直接改
转录行，也不吞掉覆盖度校验错误（fail-closed）。
"""

from __future__ import annotations

import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.sessions.portability_io._common import flatten_text, resolve_db_path

__all__ = [
    "BacktrackResult",
    "HandoffResult",
    "UserTurn",
    "backtrack_to_turn",
    "build_handoff",
    "list_user_turns",
]

_HIDDEN_DISPLAY_KINDS = frozenset({"hidden", "async_delegation_complete", "system"})
_SUMMARY_CHARS = 6000


@dataclass(frozen=True, slots=True)
class UserTurn:
    """可回退的一个用户轮次。"""

    ordinal: int
    message_id: int | str | None
    text: str
    timestamp: float | None = None

    @property
    def preview(self) -> str:
        line = " ".join(self.text.split())
        return line if len(line) <= 120 else line[:119].rstrip() + "…"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ordinal": self.ordinal,
            "message_id": self.message_id,
            "text": self.text,
            "timestamp": self.timestamp,
            "preview": self.preview,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


@dataclass(frozen=True, slots=True)
class BacktrackResult:
    """一次回退的结果。"""

    session_id: str
    ordinal: int
    prompt: str
    stashed_id: str | None
    pre_rewind_message_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "ordinal": self.ordinal,
            "prompt": self.prompt,
            "stashed_id": self.stashed_id,
            "pre_rewind_message_count": self.pre_rewind_message_count,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


@dataclass(frozen=True, slots=True)
class HandoffResult:
    """一次交接会话创建的结果。"""

    session_id: str
    source_session_id: str
    pending_prompt: str
    copied_user_turns: int
    summary_chars: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "source_session_id": self.source_session_id,
            "pending_prompt": self.pending_prompt,
            "copied_user_turns": self.copied_user_turns,
            "summary_chars": self.summary_chars,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


def _home_for(home: str | Path | None, db_path: str | Path | None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    if db_path is not None:
        return Path(db_path).expanduser().parent
    raise ValueError("必须提供 home 或 db_path 之一")


def _read_session(home: str | Path | None, db_path: str | Path | None, session_id: str):
    path = resolve_db_path(home, db_path)
    if not path.is_file():
        raise FileNotFoundError(f"会话数据库不存在：{path}")
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=path) as db:
        session = db.get_session(session_id)
        if session is None:
            raise ValueError(f"会话不存在：{session_id}")
        messages = db.get_messages(session_id)
    return session, messages


def _user_turns_from(messages: list[dict[str, Any]]) -> list[UserTurn]:
    turns: list[UserTurn] = []
    for message in messages:
        if message.get("role") != "user":
            continue
        if message.get("_compressed_summary"):
            continue
        if str(message.get("display_kind") or "") in _HIDDEN_DISPLAY_KINDS:
            continue
        text = flatten_text(message.get("content")).strip()
        if not text:
            continue
        timestamp = message.get("timestamp")
        turns.append(
            UserTurn(
                ordinal=len(turns),
                message_id=message.get("id"),
                text=text,
                timestamp=float(timestamp) if isinstance(timestamp, (int, float)) else None,
            )
        )
    return turns


def list_user_turns(
    session_id: str,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> list[UserTurn]:
    """列出会话里可回退的用户轮次（0 为最早），排除隐藏/压缩载体行。"""
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id 不能为空")
    _, messages = _read_session(home, db_path, session_id)
    return _user_turns_from(messages)


def _normalize_ordinal(ordinal: int, total: int) -> int:
    index = int(ordinal)
    if index < 0:
        index += total
    if index < 0 or index >= total:
        raise ValueError(f"用户轮次序号越界：{ordinal}（共 {total} 轮）")
    return index


def backtrack_to_turn(
    session_id: str,
    ordinal: int,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    stash: bool = True,
    stash_root: str | Path | None = None,
) -> BacktrackResult:
    """回退到第 ``ordinal`` 个用户轮次之前，并把被撤销的提示词放入暂存夹。

    覆盖度校验失败（``RewindCoverageError``）原样向上抛出，调用方必须视为
    “本次回退未发生”。
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id 不能为空")
    home_dir = _home_for(home, db_path)
    turns = list_user_turns(session_id, home_dir)
    if not turns:
        raise ValueError("会话没有可回退的用户消息")
    index = _normalize_ordinal(ordinal, len(turns))
    prompt = turns[index].text
    stashed_id: str | None = None
    if stash:
        from atlas.sessions.prompt_stash import PromptStash

        root = Path(stash_root).expanduser() if stash_root else home_dir / "prompt-stash"
        entry = PromptStash(root).add(prompt, tags=("backtrack",), session_id=session_id)
        stashed_id = entry.id
    from atlas.engine.session_sync import rewind_user_turn

    snapshot = rewind_user_turn(home_dir, session_id, index)
    if snapshot is None:
        raise ValueError(f"会话在回退前已消失：{session_id}")
    return BacktrackResult(
        session_id=session_id,
        ordinal=index,
        prompt=prompt,
        stashed_id=stashed_id,
        pre_rewind_message_count=len(snapshot.get("messages") or []),
    )


def build_handoff(
    session_id: str,
    pending_prompt: str,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    new_session_id: str | None = None,
    summary: str | None = None,
    through_user_turns: int = 0,
    repair_open_turn: bool = True,
) -> HandoffResult:
    """创建交接会话：摘要前言 + （可选）已完成的转录 + 待发送的提示词。

    ``through_user_turns=0`` 只带摘要前言与待发送提示词；大于 0 时复用
    ``fork_session_through_turn`` 复制前 N 个用户轮次。
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id 不能为空")
    if not isinstance(pending_prompt, str) or not pending_prompt.strip():
        raise ValueError("待发送的提示词不能为空")
    through = int(through_user_turns)
    if through < 0:
        raise ValueError("through_user_turns 不能为负数")
    home_dir = _home_for(home, db_path)
    if not (home_dir / "state.db").is_file():
        raise FileNotFoundError(f"会话数据库不存在：{home_dir / 'state.db'}")
    _, messages = _read_session(home_dir, None, session_id)
    turns = _user_turns_from(messages)
    if summary is None:
        from atlas.sessions.portability_io.recap import build_recap_deterministic

        summary = build_recap_deterministic(session_id, home=home_dir)
    cleaned_summary = str(summary).strip()[:_SUMMARY_CHARS]
    if not cleaned_summary:
        cleaned_summary = "【交接摘要】原会话没有可用的回顾文本。"
    new_id = str(new_session_id or "").strip() or f"handoff-{uuid.uuid4().hex[:12]}"
    preamble = {"role": "assistant", "content": f"【交接摘要】\n{cleaned_summary}"}
    from atlas.engine.session_sync import (
        append_session_message,
        fork_session_through_turn,
    )

    fork_session_through_turn(
        home_dir,
        session_id,
        new_id,
        through,
        preamble=preamble,
        repair_open_turn=repair_open_turn,
    )
    append_session_message(home_dir, new_id, "user", pending_prompt)
    with suppress(ValueError):
        from atlas.engine.state.atlas_state import SessionDB

        with SessionDB(db_path=home_dir / "state.db") as db:
            db.set_session_title(new_id, f"交接 · {new_id[-6:]}")
    return HandoffResult(
        session_id=new_id,
        source_session_id=session_id,
        pending_prompt=pending_prompt,
        copied_user_turns=min(through, len(turns)),
        summary_chars=len(cleaned_summary),
    )
