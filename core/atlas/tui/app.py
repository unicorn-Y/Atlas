"""Native interactive TUI loop for Atlas.

``run_atlas_tui`` owns the terminal for the duration of a chat session: it
decodes keys into a :class:`~atlas.tui.editor.LineEditor`, keeps persistent
history, dispatches slash commands, and renders every event the injected
orchestrator yields through :class:`~atlas.tui.event_stream.EventStreamRenderer`.

The orchestrator is duck-typed: production passes an ``AgentOrchestrator``,
tests pass a scripted in-process object with the same ``run(message,
conversation_id, **kwargs)`` async-iterator contract.  Stop cancels the current
run while keeping the conversation; the next submission continues with the same
conversation id and the transcript is reloaded from the state database.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import unicodedata
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TextIO

from atlas.tui.completion import CompletionEngine, apply_completion
from atlas.tui.editor import LineEditor, apply_key
from atlas.tui.event_stream import (
    ApprovalBroker,
    ApprovalHandler,
    EventStreamRenderer,
    TurnState,
)
from atlas.tui.history import HistoryStore
from atlas.tui.keys import KeyDecoder, KeyEvent
from atlas.tui.render import StreamWriter
from atlas.tui.session_picker import SessionPicker, default_state_db_path
from atlas.tui.slash import SlashContext, SlashHandler, dispatch_slash, is_exit_word
from atlas.tui.state import TuiSessionState
from atlas.tui.terminal import TerminalModeGuard

__all__ = [
    "AsyncReaderKeySource",
    "AtlasTuiApp",
    "KeySource",
    "StreamKeySource",
    "run_atlas_tui",
]

_EXIT_SENTINEL = object()
_DAYBREAK_LABELS = {"done": "已完成", "error": "遇到错误", "cancelled": "已停止"}


class KeySource(Protocol):
    """Async source of raw terminal input."""

    async def read(self) -> str | bytes | None:
        """Return the next chunk, or ``None``/``""`` at end of input."""


class StreamKeySource:
    """Read a blocking text stream one character at a time off the event loop."""

    def __init__(self, stream: TextIO, *, read_size: int = 1) -> None:
        self._stream = stream
        self._read_size = max(1, read_size)

    async def read(self) -> str | bytes | None:
        """Read one chunk in a worker thread."""
        return await asyncio.to_thread(self._stream.read, self._read_size)


class AsyncReaderKeySource:
    """Read an ``asyncio.StreamReader`` (real async bytes, no polling)."""

    def __init__(self, reader: asyncio.StreamReader, *, read_size: int = 64) -> None:
        self._reader = reader
        self._read_size = max(1, read_size)

    async def read(self) -> bytes | None:
        """Await the next available bytes."""
        data = await self._reader.read(self._read_size)
        return data if data else None


@dataclass(frozen=True, slots=True)
class _QueuedPrompt:
    text: str
    image_attachments: tuple[str, ...] = ()


class AtlasTuiApp:
    """The long-lived interactive session object."""

    def __init__(
        self,
        orchestrator: Any,
        *,
        conversation_id: str,
        memory: Any | None = None,
        session_db_path: str | Path | None = None,
        workspace: str | Path | None = None,
        model: str | None = None,
        model_ids: Callable[[], Sequence[str]] | None = None,
        model_lister: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        model_selector: Callable[[str], Any] | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        history_path: str | Path | None = None,
        history: HistoryStore | None = None,
        terminal_guard: TerminalModeGuard | None = None,
        slash_handlers: Mapping[str, SlashHandler] | None = None,
        approval_handler: ApprovalHandler | None = None,
        event_wrapper: Callable[[str, AsyncIterator[dict[str, Any]]], AsyncIterator[dict[str, Any]]]
        | None = None,
        pre_turn: Callable[[str], Any] | None = None,
        initial_context: str | None = None,
        on_conversation_changed: Callable[[str], Any] | None = None,
        on_done: Callable[[TurnState], Any] | None = None,
        on_error: Callable[[TurnState], Any] | None = None,
        on_turn_end: Callable[[TurnState], Any] | None = None,
        daybreak_notice: Callable[[str], Any] | None = None,
        input_source: KeySource | None = None,
        workspace_trusted: bool = True,
        multiline_submit: bool = False,
        daybreak: bool = False,
        cancel_grace_seconds: float = 2.0,
        close_memory: bool = False,
        show_initial_preview: bool = False,
        guard_alternate_screen: bool = False,
        prompt: str = "You: ",
        max_history: int = 1000,
        color: bool | None = None,
        clipboard_image_reader: Callable[[], Any] | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._memory = memory
        self._stdin = stdin
        self._stdout = stdout
        self._close_memory = close_memory
        self._prompt = prompt
        self._multiline_submit = multiline_submit
        self._clipboard_image_reader = clipboard_image_reader
        self._pending_images: list[str] = []
        self._tool_output_expanded = False
        self._tool_output_index = 0
        self._cancel_grace_seconds = max(0.0, cancel_grace_seconds)
        self._workspace_trusted = workspace_trusted
        self._event_wrapper = event_wrapper
        self._pre_turn = pre_turn
        self._initial_context = initial_context
        self._context_pending = bool(initial_context)
        self._on_conversation_changed = on_conversation_changed
        self._on_done = on_done
        self._on_error = on_error
        self._on_turn_end = on_turn_end
        self._daybreak_notice = daybreak_notice
        self._slash_handlers = slash_handlers
        self._show_initial_preview = show_initial_preview
        start_workspace = Path(workspace).expanduser() if workspace is not None else Path.cwd()
        self._session = TuiSessionState(
            conversation_id=conversation_id,
            workspace=start_workspace,
            model=model,
            daybreak=daybreak,
        )
        output_stream = stdout if stdout is not None else _default_stdout()
        self._writer = StreamWriter(output_stream, color=color)
        self._editor = LineEditor()
        self._decoder = KeyDecoder()
        self._history = history or HistoryStore(history_path, max_entries=max_history)
        self._completion = CompletionEngine(
            workspace=start_workspace,
            model_ids=model_ids,
        )
        self._picker = SessionPicker(session_db_path or default_state_db_path())
        self._broker = ApprovalBroker(approval_handler)
        self._renderer = EventStreamRenderer(self._writer, approval_broker=self._broker)
        self._input: KeySource = input_source or StreamKeySource(
            stdin if stdin is not None else _default_stdin()
        )
        self._guard = terminal_guard or TerminalModeGuard(
            stdin=stdin if stdin is not None else _default_stdin(),
            stdout=stdout if stdout is not None else _default_stdout(),
            alternate_screen=guard_alternate_screen,
        )
        self._slash_context = SlashContext(
            session=self._session,
            writer=self._writer,
            request_exit=self._request_exit,
            history=self._history,
            completion=self._completion,
            picker=self._picker,
            memory=self._memory,
            model_lister=model_lister,
            model_selector=model_selector,
            on_conversation_changed=self._handle_conversation_changed,
        )
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self._pump_task: asyncio.Task[None] | None = None
        self._exit_requested = False
        self._exit_reason = ""
        self._active_turn = False
        self._active_cancel: asyncio.Event | None = None

    @property
    def session(self) -> TuiSessionState:
        """Current conversation state (also mutated by slash handlers)."""
        return self._session

    @property
    def renderer(self) -> EventStreamRenderer:
        """Renderer used for every turn (exposed for diagnostics/tests)."""
        return self._renderer

    @property
    def editor(self) -> LineEditor:
        """The live input editor."""
        return self._editor

    # -- lifecycle ----------------------------------------------------------

    async def run(self) -> int:
        """Run until exit/EOF; always restores the terminal mode."""
        with self._guard:
            try:
                self._writer.line(
                    self._writer.dim(
                        f"Atlas TUI · 会话 {self._session.conversation_id} · "
                        f"工作目录 {self._session.workspace}"
                    )
                )
                self._writer.line(
                    self._writer.dim(
                        "输入 /help 查看命令；Ctrl-C 停止回合；Ctrl-D 退出；"
                        "Ctrl+V 粘贴图片；Ctrl+O 折叠工具输出，Alt+N/P 检查工具；Alt+Enter 换行。"
                    )
                )
                if self._show_initial_preview:
                    self._print_initial_preview()
                self._pump_task = asyncio.create_task(self._pump_input(), name="atlas-tui-input")
                await self._main_loop()
            finally:
                await self._stop_pump()
                if self._exit_requested:
                    self._writer.line("Bye!")
                await self._close_memory_if_owned()
        return 0

    async def _main_loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item is _EXIT_SENTINEL:
                break
            if isinstance(item, _QueuedPrompt):
                text = item.text
                images = item.image_attachments
            elif isinstance(item, str):
                text = item
                images = ()
            else:
                continue
            if is_exit_word(text):
                self._request_exit("word")
                break
            if text.startswith("/"):
                handled = await dispatch_slash(self._slash_context, text, self._slash_handlers)
                if self._exit_requested:
                    break
                if handled:
                    continue
            await self._run_turn(text, image_attachments=images)

    # -- input pump ---------------------------------------------------------

    async def _pump_input(self) -> None:
        try:
            while not self._exit_requested:
                chunk = await self._input.read()
                if chunk is None or chunk == "" or chunk == b"":
                    for event in self._decoder.flush():
                        self._handle_event(event)
                    self._request_exit("eof")
                    return
                for event in self._decoder.feed(chunk):
                    if self._exit_requested:
                        return
                    self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError) as exc:
            self._writer.line(self._writer.style(f"输入读取失败：{exc}", "red"))
            self._request_exit("input-error")

    def _handle_event(self, event: KeyEvent) -> None:
        action = apply_key(self._editor, event)
        if action == "submit":
            self._submit()
        elif action == "complete":
            self._complete()
        elif action == "complete_back":
            self._complete()
        elif action == "history_prev":
            previous = self._history.previous(self._editor.text)
            if previous is not None:
                self._editor.set_text(previous)
                self._redraw()
        elif action == "history_next":
            following = self._history.next()
            if following is not None:
                self._editor.set_text(following)
                self._redraw()
        elif action == "cancel":
            self._cancel()
        elif action == "eof":
            self._handle_eof()
        elif action == "escape":
            self._redraw()
        elif action == "paste_clipboard":
            self._paste_clipboard_image()
        elif action == "toggle_tool_outputs":
            self._tool_output_expanded = not self._tool_output_expanded
            self._show_tool_output()
        elif action == "next_tool_output":
            self._move_tool_output(1)
        elif action == "previous_tool_output":
            self._move_tool_output(-1)
        else:
            self._redraw()

    def _submit(self) -> None:
        text = self._editor.submission_text(collapse_newlines=not self._multiline_submit)
        self._editor.clear()
        self._editor.reset_history()
        self._history.reset_navigation()
        if not text:
            self._redraw()
            return
        self._echo_submission(text)
        try:
            self._history.append(text)
        except OSError as exc:
            self._writer.line(self._writer.dim(f"历史保存失败：{exc}"))
        if self._exit_requested:
            return
        attachments = tuple(self._pending_images)
        self._pending_images.clear()
        self._queue.put_nowait(_QueuedPrompt(text, attachments))
        if self._queue.qsize() > 0:
            self._writer.line(self._writer.card("待发队列", f"{self._queue.qsize()} 条"))
        self._redraw()

    def _paste_clipboard_image(self) -> None:
        reader = self._clipboard_image_reader
        if reader is None:
            self._writer.line(self._writer.dim("剪贴板图片读取不可用"))
            return
        try:
            image = reader()
            if inspect.isawaitable(image):
                self._writer.line(self._writer.dim("剪贴板图片读取函数必须同步返回"))
                return
            if isinstance(image, Mapping):
                data = image.get("data")
                mime = str(image.get("mime_type") or image.get("mime") or "image/png")
                if isinstance(data, str) and data.startswith("data:image/"):
                    data_url = data
                elif isinstance(data, (bytes, bytearray)):
                    data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
                else:
                    data_url = ""
            elif isinstance(image, str) and image.startswith("data:image/"):
                data_url = image
            elif isinstance(image, (bytes, bytearray)):
                data_url = f"data:image/png;base64,{base64.b64encode(image).decode('ascii')}"
            else:
                data_url = ""
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            self._writer.line(self._writer.dim(f"读取剪贴板图片失败：{exc}"))
            return
        if not data_url:
            self._writer.line(self._writer.dim("剪贴板中没有可用图片"))
            return
        if len(self._pending_images) >= 4:
            self._writer.line(self._writer.dim("每条消息最多附加 4 张图片"))
            return
        self._pending_images.append(data_url)
        self._writer.line(self._writer.card("图片附件", f"已添加 {len(self._pending_images)} 张"))

    def _move_tool_output(self, delta: int) -> None:
        tools = self._renderer.state.tool_calls
        if not tools:
            self._writer.line(self._writer.dim("当前没有工具输出"))
            return
        self._tool_output_index = (self._tool_output_index + delta) % len(tools)
        self._show_tool_output()

    def _show_tool_output(self) -> None:
        tools = self._renderer.state.tool_calls
        if not tools:
            self._writer.line(self._writer.dim("当前没有工具输出"))
            return
        self._tool_output_index %= len(tools)
        tool = tools[self._tool_output_index]
        mode = "展开" if self._tool_output_expanded else "折叠"
        self._writer.line(self._writer.card(
            f"工具检查 {self._tool_output_index + 1}/{len(tools)} · {mode}", tool.name
        ))
        if self._tool_output_expanded:
            self._writer.line(tool.result_excerpt or "（无输出摘要）")

    def _complete(self) -> None:
        result = self._completion.complete(self._editor.text, self._editor.cursor)
        if result.empty:
            return
        apply_completion(self._editor, result)
        if len(result.items) > 1:
            preview = " ".join(item.display for item in result.items[:8])
            self._writer.line(self._writer.dim(f"候选：{preview}"))
        self._redraw()

    def _handle_eof(self) -> None:
        if self._editor.text:
            if self._editor.cursor < len(self._editor.text):
                self._editor.delete()
            else:
                self._editor.backspace()
            self._redraw()
            return
        self._request_exit("eof")

    def _cancel(self) -> None:
        cancel = self._active_cancel
        if self._active_turn and cancel is not None:
            if not cancel.is_set():
                cancel.set()
                self._broker.cancel_pending()
                self._writer.line(self._writer.style("^C 正在停止当前回合（会话已保留）", "yellow"))
            return
        if self._editor.text:
            self._editor.clear()
            self._editor.reset_history()
            self._writer.line(self._writer.dim("^C 已清空输入"))
            self._redraw()
            return
        self._request_exit("ctrl-c")

    def _request_exit(self, reason: str) -> None:
        if self._exit_requested:
            return
        self._exit_requested = True
        self._exit_reason = reason
        cancel = self._active_cancel
        if cancel is not None:
            cancel.set()
            self._broker.cancel_pending()
        self._queue.put_nowait(_EXIT_SENTINEL)

    async def _stop_pump(self) -> None:
        task = self._pump_task
        if task is None:
            return
        self._pump_task = None
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    # -- turns --------------------------------------------------------------

    async def _run_turn(
        self, user_text: str, *, image_attachments: Sequence[str] = ()
    ) -> None:
        session = self._session
        conversation_id = session.conversation_id
        await self._save_title_hint(conversation_id, user_text)
        prompt = user_text
        if self._context_pending and self._initial_context:
            prompt = f"{self._initial_context}\n\nUser request:\n{prompt}"
            self._context_pending = False
        if session.daybreak:
            prompt = self._apply_daybreak(prompt)
        if self._pre_turn is not None:
            transformed = await _maybe_await(self._pre_turn(prompt))
            prompt = transformed if isinstance(transformed, str) else prompt
        cancel_event = asyncio.Event()
        self._active_cancel = cancel_event
        self._active_turn = True
        label = session.model or "Atlas"
        self._writer.write(self._writer.bold(f"{label} > "))
        self._renderer.begin_turn(session.model)
        try:
            events = self._build_events(
                prompt, conversation_id, cancel_event, image_attachments=image_attachments
            )
            await self._consume_turn(events, cancel_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - an orchestrator crash is a turn error
            await self._renderer.handle_synthetic_error(exc)
        finally:
            self._renderer.finish_turn()
            self._active_turn = False
            self._active_cancel = None
            self._redraw()
        status = self._renderer.state.status
        if status == "cancelled":
            self._reload_after_stop(conversation_id)
        await self._notify_turn_end(status)

    def _build_events(
        self, prompt: str, conversation_id: str, cancel_event: asyncio.Event,
        *, image_attachments: Sequence[str] = (),
    ) -> AsyncIterator[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "cancel_event": cancel_event,
            "workspace": str(self._session.workspace),
            "workspace_trusted": self._workspace_trusted,
        }
        if self._session.model:
            kwargs["model"] = self._session.model
        if image_attachments:
            kwargs["image_attachments"] = list(image_attachments)
        if self._broker.has_handler:
            kwargs["approval_callback"] = self._broker.orchestrator_callback
        run = getattr(self._orchestrator, "run")
        events = run(prompt, conversation_id, **_filter_call_kwargs(run, kwargs))
        if self._event_wrapper is not None:
            events = self._event_wrapper(conversation_id, events)
        return events

    async def _consume_turn(
        self, events: AsyncIterator[dict[str, Any]], cancel_event: asyncio.Event
    ) -> None:
        consumer = asyncio.create_task(self._consume_events(events), name="atlas-tui-turn")
        watcher = asyncio.create_task(
            self._enforce_cancel(cancel_event, consumer), name="atlas-tui-cancel"
        )
        try:
            await consumer
        except asyncio.CancelledError:
            if cancel_event.is_set():
                self._renderer.mark_cancelled()
            else:
                raise
        finally:
            if not watcher.done():
                watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def _enforce_cancel(
        self, cancel_event: asyncio.Event, consumer: asyncio.Task[None]
    ) -> None:
        await cancel_event.wait()
        await asyncio.sleep(self._cancel_grace_seconds)
        if not consumer.done():
            consumer.cancel()

    async def _consume_events(self, events: AsyncIterator[dict[str, Any]]) -> None:
        closer = getattr(events, "aclose", None)
        if callable(closer):
            async with aclosing(events):
                await self._pump_events(events)
        else:
            await self._pump_events(events)

    async def _pump_events(self, events: AsyncIterator[dict[str, Any]]) -> None:
        async for event in events:
            if isinstance(event, Mapping):
                event_type = str(event.get("type") or "")
                if event_type == "plan_updated":
                    self._writer.line(self._writer.card("工作流", "计划已更新"))
                elif event_type == "run_todos":
                    self._writer.line(self._writer.card("工作流", "待办已更新"))
                await self._renderer.handle(event)

    # -- resume / persistence ----------------------------------------------

    def _reload_after_stop(self, conversation_id: str) -> None:
        entries = self._picker.transcript(conversation_id, limit=200)
        self._session.transcript = list(entries)
        if entries:
            self._writer.line(
                self._writer.dim(
                    f"已保留会话 {conversation_id}，已从数据库重新载入 {len(entries)} 条消息"
                )
            )
        else:
            self._writer.line(self._writer.dim(f"已保留会话 {conversation_id}"))

    def _print_initial_preview(self) -> None:
        summary = self._picker.get(self._session.conversation_id)
        if summary is None:
            return
        entries = self._picker.transcript(self._session.conversation_id, limit=6)
        self._session.transcript = list(entries)
        self._writer.line(
            self._writer.dim(
                f"继续会话：{summary.display_title} · {summary.display_model} · "
                f"{summary.message_count} 条消息"
            )
        )
        for entry in entries:
            self._writer.line(entry.display_line())

    async def _save_title_hint(self, conversation_id: str, user_text: str) -> None:
        saver = getattr(self._memory, "save_conversation_metadata", None)
        if not callable(saver):
            return
        try:
            await _maybe_await(saver(conversation_id, title_hint=user_text))
        except (OSError, RuntimeError, ValueError) as exc:
            self._writer.line(self._writer.dim(f"会话标题保存失败：{exc}"))

    def _handle_conversation_changed(self, conversation_id: str) -> None:
        self._session.conversation_id = conversation_id
        if self._on_conversation_changed is not None:
            self._on_conversation_changed(conversation_id)

    async def _notify_turn_end(self, status: str) -> None:
        if self._on_turn_end is not None:
            try:
                await _maybe_await(self._on_turn_end(self._renderer.state))
            except (OSError, RuntimeError, ValueError) as exc:
                self._writer.line(self._writer.dim(f"回合结束回调失败：{exc}"))
        hook = self._on_done if status == "done" else self._on_error
        if hook is not None and status in {"done", "error"}:
            try:
                await _maybe_await(hook(self._renderer.state))
            except (OSError, RuntimeError, ValueError) as exc:
                self._writer.line(self._writer.dim(f"回合回调失败：{exc}"))
        notice = self._daybreak_notice
        if notice is not None and self._session.daybreak:
            label = _DAYBREAK_LABELS.get(status)
            if label:
                try:
                    await _maybe_await(notice(label))
                except (OSError, RuntimeError, ValueError) as exc:
                    self._writer.line(self._writer.dim(f"Daybreak 提示失败：{exc}"))

    async def _close_memory_if_owned(self) -> None:
        if not self._close_memory:
            return
        closer = getattr(self._memory, "close", None)
        if not callable(closer):
            return
        try:
            await _maybe_await(closer())
        except (OSError, RuntimeError) as exc:
            self._writer.line(self._writer.dim(f"关闭会话存储失败：{exc}"))

    # -- prompt rendering ---------------------------------------------------

    def _echo_submission(self, text: str) -> None:
        display = text.replace("\n", " / ")
        if self._writer.color:
            self._writer.line()
            return
        self._writer.line(f"{self._prompt}{display}")

    def _redraw(self) -> None:
        if not self._writer.color:
            return
        display = self._editor.text.replace("\n", " / ")
        self._writer.write("\r\x1b[K")
        self._writer.write(self._writer.bold(self._prompt))
        self._writer.write(display)
        column = _display_width(self._prompt + display[: self._editor.cursor])
        self._writer.write(f"\r\x1b[{column}C")


# -- public entry -----------------------------------------------------------


async def run_atlas_tui(
    orchestrator: Any,
    *,
    conversation_id: str,
    memory: Any | None = None,
    session_db_path: str | Path | None = None,
    workspace: str | Path | None = None,
    model: str | None = None,
    model_ids: Callable[[], Sequence[str]] | None = None,
    model_lister: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    model_selector: Callable[[str], Any] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    history_path: str | Path | None = None,
    history: HistoryStore | None = None,
    terminal_guard: TerminalModeGuard | None = None,
    slash_handlers: Mapping[str, SlashHandler] | None = None,
    approval_handler: ApprovalHandler | None = None,
    event_wrapper: Callable[[str, AsyncIterator[dict[str, Any]]], AsyncIterator[dict[str, Any]]]
    | None = None,
    pre_turn: Callable[[str], Any] | None = None,
    initial_context: str | None = None,
    on_conversation_changed: Callable[[str], Any] | None = None,
    on_done: Callable[[TurnState], Any] | None = None,
    on_error: Callable[[TurnState], Any] | None = None,
    on_turn_end: Callable[[TurnState], Any] | None = None,
    daybreak_notice: Callable[[str], Any] | None = None,
    input_source: KeySource | None = None,
    workspace_trusted: bool = True,
    multiline_submit: bool = False,
    daybreak: bool = False,
    cancel_grace_seconds: float = 2.0,
    close_memory: bool = False,
    show_initial_preview: bool = False,
    guard_alternate_screen: bool = False,
    prompt: str = "You: ",
    max_history: int = 1000,
    color: bool | None = None,
    clipboard_image_reader: Callable[[], Any] | None = None,
) -> int:
    """Run the native Atlas TUI until exit, returning a process exit code.

    Args:
        orchestrator: Duck-typed ``run(message, conversation_id, **kwargs)``
            async-iterator producer (``AgentOrchestrator`` in production).
        conversation_id: Conversation to append to; kept across Stop.
        memory: Optional store with async ``save_conversation_metadata``.
        session_db_path: Engine state DB for session picking and transcript reload.
        workspace: Working directory shown in prompts and sent to the run.
        model: Initial model id; ``/model`` may change it.
        slash_handlers: Slash command overrides; defaults cover the built-ins.
        approval_handler: Async callback answering tool approvals.
        input_source: Raw key source; defaults to ``stdin``.
    """
    app = AtlasTuiApp(
        orchestrator,
        conversation_id=conversation_id,
        memory=memory,
        session_db_path=session_db_path,
        workspace=workspace,
        model=model,
        model_ids=model_ids,
        model_lister=model_lister,
        model_selector=model_selector,
        stdin=stdin,
        stdout=stdout,
        history_path=history_path,
        history=history,
        terminal_guard=terminal_guard,
        slash_handlers=slash_handlers,
        approval_handler=approval_handler,
        event_wrapper=event_wrapper,
        pre_turn=pre_turn,
        initial_context=initial_context,
        on_conversation_changed=on_conversation_changed,
        on_done=on_done,
        on_error=on_error,
        on_turn_end=on_turn_end,
        daybreak_notice=daybreak_notice,
        input_source=input_source,
        workspace_trusted=workspace_trusted,
        multiline_submit=multiline_submit,
        daybreak=daybreak,
        cancel_grace_seconds=cancel_grace_seconds,
        close_memory=close_memory,
        show_initial_preview=show_initial_preview,
        guard_alternate_screen=guard_alternate_screen,
        prompt=prompt,
        max_history=max_history,
        color=color,
        clipboard_image_reader=clipboard_image_reader,
    )
    return await app.run()


# -- helpers ----------------------------------------------------------------


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _filter_call_kwargs(function: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only keyword arguments ``function`` accepts (respecting ``**kwargs``)."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return dict(kwargs)
    parameters = signature.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in parameters}


def _default_stdin() -> TextIO:
    import sys

    return sys.stdin


def _default_stdout() -> TextIO:
    import sys

    return sys.stdout


def _display_width(text: str) -> int:
    """Approximate terminal columns for a string (wide chars count as two)."""
    width = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        if unicodedata.east_asian_width(char) in {"W", "F"}:
            width += 2
        else:
            width += 1
    return width
