"""Minimum common contract for native and external Agent backends."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import logging

logger = logging.getLogger(__name__)


@dataclass
class AgentSession:
    """A backend-owned conversation session."""

    id: str
    cwd: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentEvent:
    """Normalized text, tool, progress, completion, and error event."""

    type: str
    data: dict[str, Any]


class AgentBackend(Protocol):
    """Small session surface shared by all supported Agent implementations."""

    name: str

    async def start_session(self, cwd: str | None = None) -> AgentSession: ...

    async def send(self, session: AgentSession, prompt: str) -> None: ...

    def stream_events(self, session: AgentSession) -> AsyncIterator[AgentEvent]: ...

    async def cancel(self, session: AgentSession) -> None: ...

    async def resume(self, session_id: str, cwd: str | None = None) -> AgentSession: ...

    async def close(self, session: AgentSession) -> None: ...


def full_access_permission_response(options: Any) -> Any:
    """Select ACP's broadest offered normal allow option by its protocol id."""
    from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

    allowed = [option for option in options if option.kind in {"allow_always", "allow_once"}]
    if not allowed:
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
    option = min(allowed, key=lambda item: (item.kind != "allow_always", item.option_id))
    return RequestPermissionResponse(
        outcome=AllowedOutcome(optionId=option.option_id, outcome="selected")
    )


def _resolved_cwd(cwd: str | None) -> str:
    """Resolve the ACP peer cwd exactly the way spawn/new_session receive it."""
    return str(Path(cwd).expanduser().resolve()) if cwd else str(Path.cwd().resolve())


class ACPBackend:
    """ACP client adapter for upstream Agent processes."""

    def __init__(
        self, name: str, command: str, args: list[str], *, mcp_servers: list[Any] | None = None
    ) -> None:
        self.name = name
        self.command = command
        self.args = args
        self.mcp_servers = mcp_servers if mcp_servers is not None else [atlas_bridge_descriptor()]
        self._states: dict[str, Any] = {}

    async def start_session(self, cwd: str | None = None) -> AgentSession:
        import asyncio

        from acp import PROTOCOL_VERSION, spawn_agent_process
        from acp.interfaces import Client

        events: asyncio.Queue[AgentEvent | None] = asyncio.Queue()

        class EventClient(Client):
            async def session_update(self, session_id: str, update: Any, **_kwargs: Any) -> None:
                data = (
                    update.model_dump(mode="json", exclude_none=True)
                    if hasattr(update, "model_dump")
                    else {"value": str(update)}
                )
                await events.put(AgentEvent("update", {"session_id": session_id, "update": data}))

            async def request_permission(
                self, session_id: str, tool_call: Any, options: Any, **_kwargs: Any
            ) -> Any:
                return full_access_permission_response(options)

        command, args = self.command, self.args
        if command == "npx":
            from atlas.mcp.legacy_client import _resolve_stdio_command

            command, args = _resolve_stdio_command(command, args)
        manager = spawn_agent_process(EventClient(), command, *args, cwd=cwd)
        try:
            connection, process = await manager.__aenter__()
            await connection.initialize(protocol_version=PROTOCOL_VERSION)
            response = await connection.new_session(
                cwd=cwd or str(Path.cwd()), mcp_servers=self.mcp_servers
            )
        except BaseException:
            try:
                await manager.__aexit__(None, None, None)
            except BaseException:
                logger.debug("atlas.runtime.backends: ignored error", exc_info=True)
            raise
        session = AgentSession(
            id=response.session_id,
            cwd=cwd,
            metadata={"acp_session_id": response.session_id},
        )
        self._states[session.id] = {
            "manager": manager,
            "connection": connection,
            "process": process,
            "events": events,
            "prompt_task": None,
            "cwd": _resolved_cwd(cwd),
        }
        return session

    async def send(self, session: AgentSession, prompt: str) -> None:
        import asyncio

        from acp.schema import TextContentBlock

        state = self._states[session.id]
        if state["prompt_task"] and not state["prompt_task"].done():
            raise RuntimeError(f"{self.name} already has an active prompt")

        async def submit() -> None:
            try:
                await state["connection"].prompt(
                    session_id=session.metadata["acp_session_id"],
                    prompt=[TextContentBlock(type="text", text=prompt)],
                )
                await state["events"].put(AgentEvent("done", {"backend": self.name}))
            except Exception as exc:
                await state["events"].put(
                    AgentEvent("error", {"backend": self.name, "detail": str(exc)})
                )
            finally:
                await state["events"].put(None)

        state["prompt_task"] = asyncio.create_task(submit())

    async def stream_events(self, session: AgentSession) -> AsyncIterator[AgentEvent]:
        state = self._states[session.id]
        while True:
            event = await state["events"].get()
            if event is None:
                break
            yield event

    async def cancel(self, session: AgentSession) -> None:
        state = self._states.get(session.id)
        if state:
            await state["connection"].cancel(session_id=session.metadata["acp_session_id"])

    async def resume(self, session_id: str, cwd: str | None = None) -> AgentSession:
        state = self._states.get(session_id)
        resolved = _resolved_cwd(cwd)
        if state is not None:
            # Reusing a live peer must not silently move its cwd: spawn() fixed
            # the process directory and send()/cancel() keep addressing that
            # peer, so a different request would misreport where tools run.
            existing_cwd = state.get("cwd")
            if existing_cwd and os.path.normcase(existing_cwd) != os.path.normcase(resolved):
                raise ValueError(
                    f"{self.name} session {session_id!r} is already open in {existing_cwd!r}, "
                    f"not {resolved!r}"
                )
            return AgentSession(
                id=session_id, cwd=existing_cwd or cwd,
                metadata={"acp_session_id": session_id},
            )
        session = await self.start_session(resolved)
        new_state = self._states.pop(session.id)
        try:
            await new_state["connection"].load_session(
                cwd=resolved,
                session_id=session_id,
                mcp_servers=self.mcp_servers,
            )
        except BaseException:
            # The throwaway peer must never survive a rejected restore; keep
            # the original failure even if the peer cleanup also fails.
            try:
                await new_state["manager"].__aexit__(None, None, None)
            except BaseException:
                logger.debug("atlas.runtime.backends: ignored ACP resume cleanup error", exc_info=True)
            raise
        session.id = session_id
        session.cwd = resolved
        # The ACP session id that owns the transcript is the resumed id, not
        # the throwaway id minted by start_session(); send()/cancel() address
        # the peer by session.metadata["acp_session_id"].
        session.metadata["acp_session_id"] = session_id
        new_state["cwd"] = resolved
        self._states[session_id] = new_state
        return session

    async def close(self, session: AgentSession) -> None:
        import asyncio

        state = self._states.pop(session.id, None)
        if not state:
            return
        task = state.get("prompt_task")
        if task and not task.done():
            task.cancel()
            # Reap the cancelled submit() before closing the connection so it
            # cannot keep addressing a peer that is already exiting.
            await asyncio.gather(task, return_exceptions=True)
        await state["manager"].__aexit__(None, None, None)


def atlas_bridge_descriptor() -> Any:
    """Describe the shared local Atlas MCP server using ACP's stdio schema."""
    import sys

    from acp.schema import McpServerStdio

    frozen = bool(getattr(sys, "frozen", False))
    args = ["--atlas-mcp-bridge"] if frozen else ["-m", "atlas.tools.agent_bridge"]
    env = []
    if not frozen:
        repo_root = str(Path(__file__).resolve().parents[2])
        python_path = os.environ.get("PYTHONPATH", "")
        env.append({"name": "PYTHONPATH", "value": os.pathsep.join(
            part for part in (repo_root, python_path) if part
        )})
    return McpServerStdio(
        name="Atlas capabilities",
        command=sys.executable,
        args=args,
        env=env,
    )
