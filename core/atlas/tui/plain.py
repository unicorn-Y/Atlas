"""Plain-text fallback loop for ``atlas chat --cli``.

The native TUI is the default, but the CLI flag keeps a line-oriented mode with
no key decoding, no ANSI and no terminal mode changes.  It reuses the same
orchestrator lifecycle, slash dispatch and event renderer as the TUI so both
surfaces stay behaviorally aligned.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from atlas.tui.completion import CompletionEngine
from atlas.tui.event_stream import ApprovalBroker, ApprovalHandler, EventStreamRenderer
from atlas.tui.history import HistoryStore
from atlas.tui.render import StreamWriter, is_tty
from atlas.tui.session_picker import SessionPicker, default_state_db_path
from atlas.tui.slash import SlashContext, SlashHandler, dispatch_slash, is_exit_word
from atlas.tui.state import TuiSessionState

__all__ = ["run_atlas_plain"]


async def run_atlas_plain(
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
    slash_handlers: Mapping[str, SlashHandler] | None = None,
    approval_handler: ApprovalHandler | None = None,
    pre_turn: Callable[[str], Any] | None = None,
    initial_context: str | None = None,
    event_wrapper: Callable[[str, AsyncIterator[dict[str, Any]]], AsyncIterator[dict[str, Any]]]
    | None = None,
    on_conversation_changed: Callable[[str], Any] | None = None,
    workspace_trusted: bool = True,
    daybreak: bool = False,
    close_memory: bool = False,
    prompt: str = "You: ",
) -> int:
    """Run the line-oriented chat loop until EOF/exit."""
    import sys

    input_stream = stdin if stdin is not None else sys.stdin
    writer = StreamWriter(stdout if stdout is not None else sys.stdout, color=False)
    session = TuiSessionState(
        conversation_id=conversation_id,
        workspace=Path(workspace).expanduser() if workspace is not None else Path.cwd(),
        model=model,
        daybreak=daybreak,
    )
    history = HistoryStore(history_path)
    completion = CompletionEngine(workspace=session.workspace, model_ids=model_ids)
    picker = SessionPicker(session_db_path or default_state_db_path())
    broker = ApprovalBroker(approval_handler)
    renderer = EventStreamRenderer(writer, approval_broker=broker)
    exit_requested = False
    context_pending = bool(initial_context)

    def request_exit(reason: str) -> None:
        nonlocal exit_requested
        del reason
        exit_requested = True

    context = SlashContext(
        session=session,
        writer=writer,
        request_exit=request_exit,
        history=history,
        completion=completion,
        picker=picker,
        memory=memory,
        model_lister=model_lister,
        model_selector=model_selector,
        on_conversation_changed=on_conversation_changed,
    )

    while not exit_requested:
        writer.write(prompt)
        try:
            line = await asyncio.to_thread(input_stream.readline)
        except (KeyboardInterrupt, EOFError):
            writer.line("Bye!")
            await _close_memory(memory, close_memory)
            return 0
        if not line:
            writer.line("Bye!")
            break
        text = line.strip()
        if text and not is_tty(input_stream):
            writer.line(text)
        if not text:
            continue
        try:
            history.append(text)
        except OSError as exc:
            writer.line(writer.dim(f"历史保存失败：{exc}"))
        if is_exit_word(text):
            writer.line("Bye!")
            break
        if text.startswith("/"):
            handled = await dispatch_slash(context, text, slash_handlers)
            if exit_requested:
                writer.line("Bye!")
                break
            if handled:
                continue
        await _save_title_hint(memory, session.conversation_id, text)
        prompt_text = text
        if context_pending and initial_context:
            prompt_text = f"{initial_context}\n\nUser request:\n{prompt_text}"
            context_pending = False
        if session.daybreak:
            prompt_text = _apply_daybreak(prompt_text)
        if pre_turn is not None:
            transformed = pre_turn(prompt_text)
            if asyncio.iscoroutine(transformed):
                transformed = await transformed
            prompt_text = transformed if isinstance(transformed, str) else prompt_text
        cancel_event = asyncio.Event()
        writer.write(f"{session.model or 'Atlas'} > ")
        renderer.begin_turn(session.model)
        kwargs: dict[str, Any] = {
            "cancel_event": cancel_event,
            "workspace": str(session.workspace),
            "workspace_trusted": workspace_trusted,
        }
        if session.model:
            kwargs["model"] = session.model
        if broker.has_handler:
            kwargs["approval_callback"] = broker.orchestrator_callback
        try:
            events = orchestrator.run(prompt_text, session.conversation_id, **kwargs)
            if event_wrapper is not None:
                events = event_wrapper(session.conversation_id, events)
            async for event in events:
                if isinstance(event, Mapping):
                    await renderer.handle(event)
        except (OSError, RuntimeError, ValueError) as exc:
            await renderer.handle_synthetic_error(exc)
        finally:
            renderer.finish_turn()
        writer.line()

    await _close_memory(memory, close_memory)
    return 0


async def _save_title_hint(memory: Any | None, conversation_id: str, text: str) -> None:
    saver = getattr(memory, "save_conversation_metadata", None)
    if not callable(saver):
        return
    try:
        result = saver(conversation_id, title_hint=text)
        if asyncio.iscoroutine(result):
            await result
    except (OSError, RuntimeError, ValueError):
        return


def _apply_daybreak(text: str) -> str:
    try:
        from atlas.daybreak import daybreak_prompt
    except ImportError:
        return text
    try:
        return daybreak_prompt(text)
    except (RuntimeError, ValueError):
        return text


async def _close_memory(memory: Any | None, close_memory: bool) -> None:
    if not close_memory:
        return
    closer = getattr(memory, "close", None)
    if not callable(closer):
        return
    result = closer()
    if asyncio.iscoroutine(result):
        await result
