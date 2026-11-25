"""Slash-command dispatch for the native Atlas TUI.

Handlers are injectable: the CLI can override ``/cd``, ``/app`` or ``/model``
with real side effects while the TUI keeps working defaults for anything not
overridden.  A handler returns ``True`` when it consumed the line; returning
``False`` lets the line fall through to the model as a normal message.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.tui.commands import SLASH_COMMANDS, find_command
from atlas.tui.completion import CompletionEngine
from atlas.tui.history import HistoryStore
from atlas.tui.render import StreamWriter
from atlas.tui.session_picker import ResumeView, SessionPicker
from atlas.tui.state import TuiSessionState

__all__ = [
    "DEFAULT_SLASH_HANDLERS",
    "SlashContext",
    "SlashHandler",
    "dispatch_slash",
    "is_exit_word",
]

SlashHandler = Callable[["SlashContext", str], Awaitable[bool] | bool]

_DAYBREAK_CHOICES = frozenset({"", "on", "off", "status"})


@dataclass(slots=True)
class SlashContext:
    """Everything a slash handler may need, injected by the app loop."""

    session: TuiSessionState
    writer: StreamWriter
    request_exit: Callable[[str], None]
    history: HistoryStore | None = None
    completion: CompletionEngine | None = None
    picker: SessionPicker | None = None
    memory: Any | None = None
    model_lister: Callable[[], Sequence[Mapping[str, Any]]] | None = None
    model_selector: Callable[[str], Any] | None = None
    on_conversation_changed: Callable[[str], None] | None = None
    extra_handlers: Mapping[str, SlashHandler] | None = None

    def write(self, text: str = "") -> None:
        """Write one plain line."""
        self.writer.line(text)

    def write_dim(self, text: str) -> None:
        """Write one dim line."""
        self.writer.line(self.writer.dim(text))

    def write_error(self, text: str) -> None:
        """Write one red line."""
        self.writer.line(self.writer.style(text, "red"))


async def dispatch_slash(
    context: SlashContext,
    line: str,
    handlers: Mapping[str, SlashHandler] | None = None,
) -> bool:
    """Dispatch ``line`` to an injected or default handler.

    Unknown slash commands print a hint and are consumed so a mistyped path
    can never be silently sent to the model.
    """
    stripped = line.strip()
    if not stripped:
        return True
    name = stripped.split(maxsplit=1)[0]
    canonical = find_command(name)
    key = canonical.name if canonical is not None else name.lower()
    argument = stripped[len(name) :].strip()
    handler = None
    if handlers is not None:
        handler = handlers.get(key) or handlers.get(name.lower())
    if handler is None and context.extra_handlers is not None:
        handler = context.extra_handlers.get(key)
    if handler is None:
        handler = DEFAULT_SLASH_HANDLERS.get(key)
    if handler is None:
        context.write_error(f"未知命令：{name}（输入 /help 查看可用命令）")
        return True
    result = handler(context, argument)
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


# -- default handlers -------------------------------------------------------


async def _help(context: SlashContext, argument: str) -> bool:
    del argument
    context.write("可用命令：")
    for spec in SLASH_COMMANDS:
        aliases = " / ".join(spec.aliases)
        suffix = f"（别名 {aliases}）" if aliases else ""
        context.write(f"  {spec.usage or spec.name} — {spec.summary}{suffix}")
    context.write("Ctrl-C 停止当前回合，Ctrl-D 或 Ctrl-C（空输入）退出。")
    return True


async def _quit(context: SlashContext, argument: str) -> bool:
    del argument
    context.request_exit("slash")
    return True


async def _pwd(context: SlashContext, argument: str) -> bool:
    del argument
    context.write(f"工作目录：{context.session.workspace}")
    return True


async def _cd(context: SlashContext, argument: str) -> bool:
    destination = argument.strip() if argument else ""
    if not destination:
        context.write("用法：/cd <目录绝对路径> | /cd --none（清除会话目录关联，保留当前终端目录）")
        return True
    if destination == "--none":
        context.session.workspace = Path.cwd().resolve()
        await _update_memory_workspace(context, "")
        context.write(f"已清除会话工作目录关联；当前终端目录：{context.session.workspace}")
        _refresh_completion(context)
        return True
    try:
        target = Path(destination).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        context.write_error(f"切换工作目录失败：{exc}")
        return True
    if not target.is_dir():
        context.write_error(f"不是目录：{target}")
        return True
    context.session.workspace = target
    await _update_memory_workspace(context, str(target))
    context.write(f"工作目录：{target}")
    _refresh_completion(context)
    return True


async def _model(context: SlashContext, argument: str) -> bool:
    model_id = argument.strip() if argument else ""
    if not model_id:
        context.write(f"当前模型：{context.session.model or '默认'}")
        context.write("用法：/model <模型 ID>；/models 查看全部")
        return True
    selector = context.model_selector
    if selector is not None:
        try:
            result = selector(model_id)
            if inspect.isawaitable(result):
                await result
        except ValueError as exc:
            context.write_error(str(exc))
            return True
    context.session.model = model_id
    context.write(f"已切换模型：{model_id}")
    return True


async def _models(context: SlashContext, argument: str) -> bool:
    del argument
    lister = context.model_lister
    if lister is None:
        context.write(f"当前模型：{context.session.model or '默认'}")
        return True
    rows = list(lister())
    if not rows:
        context.write("没有可用模型。")
        return True
    for row in rows:
        model_id = str(row.get("id") or "")
        star = " *" if row.get("selected") else ""
        favorite = " ★" if row.get("favorite") else ""
        name = str(row.get("name") or model_id)
        context.write(f"  {model_id}{star}{favorite} — {name}")
    return True


async def _sessions(context: SlashContext, argument: str) -> bool:
    del argument
    picker = context.picker
    if picker is None:
        context.write("会话选择不可用：未配置状态数据库。")
        return True
    sessions = picker.list_sessions()
    if not sessions:
        context.write("没有可恢复的会话。")
        return True
    context.write("可恢复的会话：")
    for row in picker.render_rows(sessions):
        context.write(row)
    context.write("使用 /resume <序号|会话 ID> 恢复。")
    return True


async def _resume(context: SlashContext, argument: str) -> bool:
    selector = argument.strip() if argument else ""
    picker = context.picker
    if picker is None:
        context.write("会话选择不可用：未配置状态数据库。")
        return True
    if not selector:
        context.write("用法：/resume <序号|会话 ID>；/sessions 查看列表")
        return True
    view = picker.resume(selector)
    if view is None:
        context.write_error(f"找不到会话：{selector}")
        return True
    _apply_resume(context, view)
    return True


async def _daybreak(context: SlashContext, argument: str) -> bool:
    choice = (argument or "").strip().lower()
    if choice not in _DAYBREAK_CHOICES:
        context.write("用法：/daybreak [on|off|status]")
        return True
    if choice == "status":
        state = "已开启" if context.session.daybreak else "已关闭"
        context.write(f"Daybreak 长任务模式{state}")
        return True
    context.session.daybreak = choice == "on" if choice else not context.session.daybreak
    state = "已开启" if context.session.daybreak else "已关闭"
    context.write(f"Daybreak 长任务模式{state}")
    return True


DEFAULT_SLASH_HANDLERS: Mapping[str, SlashHandler] = {
    "/help": _help,
    "/exit": _quit,
    "/quit": _quit,
    "/pwd": _pwd,
    "/cd": _cd,
    "/model": _model,
    "/models": _models,
    "/sessions": _sessions,
    "/resume": _resume,
    "/daybreak": _daybreak,
}


# -- shared helpers ---------------------------------------------------------


def _apply_resume(context: SlashContext, view: ResumeView) -> None:
    context.session.conversation_id = view.session.session_id
    context.session.transcript = list(view.messages)
    context.session.title = view.session.title or None
    cwd = view.session.cwd
    if cwd:
        candidate = Path(cwd).expanduser()
        if candidate.is_dir():
            context.session.workspace = candidate
            _refresh_completion(context)
    context.write(
        f"已恢复会话：{view.session.display_title} · {view.session.display_model} · "
        f"{view.session.message_count} 条消息"
    )
    context.write_dim(f"会话 ID：{view.session.session_id}")
    if view.messages:
        context.write("最近消息：")
        for line in view.preview_lines():
            context.write(line)
    else:
        context.write_dim("（该会话还没有消息）")
    if context.on_conversation_changed is not None:
        context.on_conversation_changed(view.session.session_id)


async def _update_memory_workspace(context: SlashContext, workspace: str) -> None:
    memory = context.memory
    if memory is None:
        return
    update = getattr(memory, "update_conversation", None)
    if not callable(update):
        return
    try:
        result = update(context.session.conversation_id, workspace=workspace)
        if inspect.isawaitable(result):
            await result
    except (OSError, RuntimeError, ValueError) as exc:
        context.write_error(f"会话工作目录关联更新失败：{exc}")


def _refresh_completion(context: SlashContext) -> None:
    if context.completion is not None:
        context.completion.set_workspace(context.session.workspace)


def is_exit_word(text: str) -> bool:
    """Recognize the bare ``quit``/``exit`` words kept from the legacy loop."""
    return text.strip().lower() in {"quit", "exit"}
