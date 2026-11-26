"""会话导出/回顾共用的只读访问层。

统一解析 ``home`` / ``db_path`` 两种寻址方式，并把 SessionDB 的消息投影扁平化成
可渲染的文本。这里的函数只读取会话，不写任何转录行。
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "SessionNotFoundError",
    "flatten_text",
    "format_epoch",
    "iso_timestamp",
    "load_session_export",
    "resolve_db_path",
    "resolve_export_call",
    "split_home_or_db",
    "tool_call_parts",
]


class SessionNotFoundError(ValueError):
    """请求的会话在目标数据库中不存在。"""


def resolve_db_path(home: str | Path | None, db_path: str | Path | None) -> Path:
    """把 ``home`` / ``db_path`` 归一成 state.db 路径；两者必须给出其一。"""
    if db_path is not None:
        return Path(db_path).expanduser()
    if home is not None:
        return Path(home).expanduser() / "state.db"
    raise ValueError("必须提供 home 或 db_path 之一")


def split_home_or_db(value: str | Path) -> tuple[Path | None, Path | None]:
    """把位置参数里的 home/db 目标拆开：``.db`` 文件 → db_path，否则当作 home。"""
    path = Path(value).expanduser()
    if path.is_file() or path.suffix.casefold() == ".db":
        return None, path
    return path, None


def resolve_export_call(
    args: tuple[Any, ...],
    *,
    home: str | Path | None = None,
    db_path: str | Path | None = None,
    output_path: str | Path | None = None,
) -> tuple[str | Path | None, str | Path | None, Path]:
    """兼容 ``(sid, home, out)`` 与 ``(sid, out, home=...)`` 两种调用形态。"""
    resolved_home: str | Path | None = home
    resolved_db: str | Path | None = db_path
    resolved_output = Path(output_path).expanduser() if output_path is not None else None
    if len(args) > 2:
        raise TypeError("导出函数最多接受两个位置参数（home/db、输出路径）")

    def _assign_target(value: str | Path) -> None:
        nonlocal resolved_home, resolved_db
        if resolved_home is not None or resolved_db is not None:
            raise TypeError("home/db 目标被重复指定")
        resolved_home, resolved_db = split_home_or_db(value)

    if len(args) == 2:
        if output_path is not None:
            raise TypeError("输出路径被重复指定")
        _assign_target(args[0])
        resolved_output = Path(args[1]).expanduser()
    elif len(args) == 1:
        if resolved_output is None and resolved_home is None and resolved_db is None:
            resolved_output = Path(args[0]).expanduser()
        elif resolved_home is None and resolved_db is None:
            _assign_target(args[0])
        else:
            if resolved_output is not None:
                raise TypeError("输出路径被重复指定")
            resolved_output = Path(args[0]).expanduser()
    if resolved_output is None:
        raise ValueError("必须提供输出路径")
    return resolved_home, resolved_db, resolved_output


def load_session_export(
    session_id: str,
    *,
    home: str | Path | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """读取一个会话的完整导出投影（含压缩归档的可见历史）。"""
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id 不能为空")
    path = resolve_db_path(home, db_path)
    if not path.is_file():
        raise FileNotFoundError(f"会话数据库不存在：{path}")
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=path) as db:
        payload = db.export_session(session_id, include_compacted=True)
    if payload is None:
        raise SessionNotFoundError(f"会话不存在：{session_id}")
    payload["messages"] = list(payload.get("messages") or [])
    return payload


def flatten_text(content: Any) -> str:
    """把消息 ``content``（字符串或块列表）压成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [flatten_text(item) for item in content]
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        for key in ("text", "content", "output"):
            value = content.get(key)
            if isinstance(value, str):
                return value
        return json.dumps(content, ensure_ascii=False, default=str)
    return str(content)


def tool_call_parts(tool_call: Any) -> tuple[str, dict[str, Any]]:
    """从工具调用条目取出 ``(名称, 参数)``；参数既可为 JSON 文本也可为对象。"""
    if not isinstance(tool_call, dict):
        return "", {}
    function = tool_call.get("function")
    if isinstance(function, dict):
        name = str(function.get("name") or "")
        raw = function.get("arguments")
    else:
        name = str(tool_call.get("name") or "")
        raw = tool_call.get("arguments")
        if raw is None:
            raw = tool_call.get("input")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raw = {}
    return name, raw if isinstance(raw, dict) else {}


def format_epoch(value: Any) -> float | None:
    """把常见时间戳（epoch 数字/数字文本）转成 float；非法值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def iso_timestamp(value: Any) -> str:
    """把 epoch 时间戳渲染成 UTC ISO-8601；缺失/非法值返回空字符串。"""
    number = format_epoch(value)
    if number is None:
        return ""
    try:
        moment = datetime.fromtimestamp(number, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.isoformat().replace("+00:00", "Z")
