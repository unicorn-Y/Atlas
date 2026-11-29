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
    "handle_dwf",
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
    #: Optional durable-run hooks; the CLI injects a real resume callback and
    #: tests can replace all three. Defaults read/cancel the workflow journal.
    workflow_run_lister: Callable[[str, int], Sequence[Mapping[str, Any]]] | None = None
    workflow_cancel: Callable[[str], Any] | None = None
    workflow_resume: Callable[[str], Any] | None = None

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


def _run_label(row: Mapping[str, Any]) -> str:
    graph = row.get("graph") if isinstance(row.get("graph"), dict) else {}
    label = str(graph.get("goal") or graph.get("name") or "").strip()
    if not label and isinstance(graph.get("args"), dict):
        label = str(graph["args"].get("name") or "").strip()
    return (label[:80] or str(row.get("workflow_id") or "")[:12])


def _run_resumable(row: Mapping[str, Any]) -> bool:
    return str(row.get("status") or "") in {"paused", "stopped"}


async def handle_dwf(context: SlashContext, argument: str) -> bool:
    """``/dwf``: list, cancel, or resume this session's durable workflow runs.

    Viewing and cancelling touch the journal directly.  Resuming starts an
    engine, so it is delegated to the injected callback; without one the
    command explains which surface can do it instead of pretending.
    """

    import shlex

    from atlas.workflow.journal import WorkflowJournal

    try:
        tokens = shlex.split(argument or "")
    except ValueError:
        tokens = (argument or "").split()
    action = tokens[0].lower() if tokens else "list"
    if action in {"list", "ls"} and len(tokens) <= 1:
        try:
            lister = context.workflow_run_lister
            rows = list(lister(context.session.conversation_id, 20)) if lister else list(
                WorkflowJournal().runs_for_conversation(
                    context.session.conversation_id, limit=20,
                )
            )
        except Exception as exc:  # noqa: BLE001 - a broken journal prints, never crashes
            context.write_error(f"工作流运行列表不可用：{exc}")
            return True
        if not rows:
            context.write("本会话还没有动态工作流运行。")
            return True
        context.write("本会话的工作流运行：")
        for row in rows:
            status = str(row.get("status") or "")
            resumable = "可恢复" if _run_resumable(row) else "不可恢复"
            updated = str(row.get("updated_at") or "")
            context.write(
                f"  {row.get('workflow_id')} · {_run_label(row)} · {status} · "
                f"{resumable} · 更新于 {updated}"
            )
        context.write("用法：/dwf cancel [runId]；/dwf resume <runId>")
        return True
    if action == "cancel":
        run_id = tokens[1] if len(tokens) > 1 else ""
        try:
            lister = context.workflow_run_lister
            rows = list(lister(context.session.conversation_id, 20)) if lister else list(
                WorkflowJournal().runs_for_conversation(
                    context.session.conversation_id, limit=20,
                )
            )
        except Exception as exc:  # noqa: BLE001
            context.write_error(f"工作流运行列表不可用：{exc}")
            return True
        live = [row for row in rows if str(row.get("status") or "") in {"running", "paused"}]
        if not run_id:
            if len(live) == 1:
                run_id = str(live[0].get("workflow_id") or "")
            elif not live:
                context.write("没有正在运行或已暂停的工作流。")
                return True
            else:
                context.write("有多个可取消的运行，请指定 runId：")
                for row in live:
                    context.write(f"  /dwf cancel {row.get('workflow_id')}")
                return True
        try:
            if context.workflow_cancel is not None:
                outcome = context.workflow_cancel(run_id)
                if inspect.isawaitable(outcome):
                    await outcome
            else:
                WorkflowJournal().request_cancel(run_id)
        except KeyError:
            context.write_error(f"找不到工作流运行：{run_id}")
            return True
        except Exception as exc:  # noqa: BLE001
            context.write_error(f"取消工作流失败：{exc}")
            return True
        context.write(f"已请求取消工作流 {run_id}。")
        return True
    if action == "resume":
        if len(tokens) < 2:
            context.write("用法：/dwf resume <runId>")
            return True
        run_id = tokens[1]
        if context.workflow_resume is None:
            context.write_error(
                "当前终端没有工作流恢复通道；请在 Atlas 桌面端的运行面板恢复，"
                "或使用 Atlas 服务 API。"
            )
            return True
        try:
            outcome = context.workflow_resume(run_id)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except KeyError:
            context.write_error(f"找不到工作流运行：{run_id}")
            return True
        except Exception as exc:  # noqa: BLE001
            context.write_error(f"恢复工作流失败：{exc}")
            return True
        status = ""
        if isinstance(outcome, Mapping):
            status = f"（{outcome.get('status') or outcome.get('outcome') or '已接受'}）"
        context.write(f"已请求恢复工作流 {run_id}{status}。")
        return True
    context.write("用法：/dwf [list|cancel [runId]|resume <runId>]")
    return True


async def _dwf(context: SlashContext, argument: str) -> bool:
    return await handle_dwf(context, argument)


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
    "/dwf": _dwf,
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
