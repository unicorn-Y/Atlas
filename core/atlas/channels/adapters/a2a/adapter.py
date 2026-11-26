"""Outbound A2A client adapter: card discovery, ``message/send`` and SSE streaming.

``A2AAdapter`` is the *client* half of A2A interop (the server half lives in
:mod:`~atlas.channels.adapters.a2a.server`).  ``start`` discovers the remote
Agent Card through ``GET {base}/.well-known/agent.json`` and validates it;
``send`` redacts, chunks, opens one task per piece and waits for a terminal
state (polling ``tasks/get``, or consuming ``message/stream`` SSE frames when
``streaming`` is configured).  Inbound tasks pushed at *this* process are
dispatched by the server as :class:`MessageEvent` objects with
``chat_id=contextId``.

Only stdlib + httpx are required, so :meth:`is_available` is always True.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlsplit

from atlas.channels.adapters.a2a.agent_card import AgentCard, agent_card_url
from atlas.channels.adapters.a2a.protocol import (
    ERR_UNAUTHORIZED,
    METHOD_SEND,
    METHOD_STREAM,
    METHOD_TASKS_GET,
    ROLE_USER,
    Task,
    TaskState,
    new_context_id,
    new_message_id,
)
from atlas.channels.chunking import plan_long_reply
from atlas.channels.contract import (
    Attachment,
    ChannelAdapter,
    ChannelAdapterError,
    MessageEvent,
    SendResult,
    causality_fields,
)
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

DEFAULT_MAX_MESSAGE_LENGTH = 8_000
MAX_REPLY_MESSAGES = 6
DEFAULT_TIMEOUT = 60.0
DEFAULT_POLL_INTERVAL = 0.25


class A2AProtocolError(RuntimeError):
    """A peer returned a JSON-RPC error / unusable HTTP status."""

    def __init__(
        self, message: str, code: int = 0, data: Any = None, *, retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.code = int(code)
        self.data = data
        self.retryable = bool(retryable)


class A2AAdapter(ChannelAdapter):
    """Talk to one remote A2A agent (``agent_url``)."""

    name = "a2a"
    max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.agent_url = str(config.get("agent_url") or "").strip()
        self.bearer_token = str(config.get("bearer_token") or "").strip()
        self.account = str(config.get("account") or "")
        try:
            self.timeout = float(config.get("timeout") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            self.timeout = DEFAULT_TIMEOUT
        try:
            self.max_message_length = max(
                1, int(config.get("max_message_length") or DEFAULT_MAX_MESSAGE_LENGTH)
            )
        except (TypeError, ValueError):
            self.max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
        self.poll_interval = float(config.get("poll_interval") or DEFAULT_POLL_INTERVAL)
        self.streaming = bool(config.get("streaming", False))
        self._client_factory = config.get("client_factory")
        self.trust_env = bool(config.get("trust_env", False))
        self._client: Any = None
        self.card: AgentCard | None = None
        self._rpc_url = ""
        self._stream_url = ""

    # -- availability / lifecycle --------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        return True

    def account_id(self) -> str:
        return self.account

    async def start(self) -> None:
        if not self.agent_url:
            raise ChannelAdapterError("a2a: agent_url is required")
        if self._client is None:
            self._client = await self._make_client()
        await self._discover()

    async def _make_client(self):
        if self._client_factory is None:
            import httpx

            return httpx.AsyncClient(timeout=self.timeout, trust_env=self.trust_env)
        factory = self._client_factory
        value = factory(timeout=self.timeout)
        if asyncio.iscoroutine(value):
            value = await value
        return value

    async def stop(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _discover(self) -> AgentCard:
        """Fetch + validate the peer card; caches the JSON-RPC endpoint."""
        url = agent_card_url(self.agent_url)
        try:
            response = await self._client.get(url, headers=self._headers())
        except Exception as exc:
            logger.exception("A2A card discovery failed")
            raise ChannelAdapterError(f"a2a: card discovery failed: {exc}") from exc
        if response.status_code != 200:
            raise ChannelAdapterError(
                f"a2a: card discovery returned HTTP {response.status_code}"
            )
        try:
            card = AgentCard.from_dict(response.json())
        except (ValueError, TypeError) as exc:
            raise ChannelAdapterError(f"a2a: invalid agent card: {exc}") from exc
        self.card = card
        rpc_url = card.url.rstrip("/")
        path = urlsplit(rpc_url).path
        if not path or path == "/":
            rpc_url = f"{rpc_url}/a2a"
        self._rpc_url = rpc_url
        self._stream_url = rpc_url if rpc_url.endswith("/stream") else f"{rpc_url}/stream"
        logger.info("[a2a] discovered %r at %s (streaming=%s)",
                    card.name, self._rpc_url, card.supports("streaming"))
        return card

    # -- outbound ------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Redact → plan → send every piece as an A2A task; never truncates."""
        if self._client is None:
            return SendResult(ok=False, error="a2a: not connected")
        if attachments:
            # A2A file parts carry URLs; local paths cannot be offered to a peer.
            logger.debug("[a2a] attachments are not uploaded, text only (%d)", len(attachments))
        body = redact_for_egress(str(content or ""))
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        context_id = str(chat_id or "").strip() or new_context_id()
        message_id = ""
        reply_target = str(reply_to or "")
        for piece in plan.messages:
            result = await self._send_piece(context_id, piece, reply_target)
            if not result.ok:
                return result
            message_id = result.message_id or message_id
            reply_target = ""  # only the first piece continues the referenced task
        return SendResult(ok=True, message_id=message_id)

    async def _send_piece(self, context_id: str, text: str, task_id: str = "") -> SendResult:
        params: dict[str, Any] = {
            "message": {
                "role": ROLE_USER,
                "parts": [{"kind": "text", "text": text, "mimeType": "text/plain"}],
                "messageId": new_message_id(),
                "contextId": context_id,
            }
        }
        if task_id:
            params["taskId"] = task_id
        try:
            if self.streaming:
                return await self._send_streaming(params)
            result = await self._rpc(METHOD_SEND, params)
            return await self._await_task_result(result)
        except A2AProtocolError as exc:
            return SendResult(ok=False, error=f"a2a: {exc}", retryable=exc.retryable)
        except Exception as exc:
            logger.exception("A2A send failed")
            return SendResult(ok=False, error=f"a2a: {exc}", retryable=True)

    async def _await_task_result(self, result: dict[str, Any]) -> SendResult:
        task_payload = result.get("task") if isinstance(result, dict) else None
        if not isinstance(task_payload, dict):
            raise A2AProtocolError("message/send returned no task")
        task = Task.from_dict(task_payload)
        deadline = time.monotonic() + self.timeout
        while not task.is_terminal and task.state is not TaskState.INPUT_REQUIRED:
            if time.monotonic() > deadline:
                return SendResult(
                    ok=False,
                    message_id=task.id,
                    error=f"a2a: task {task.id} did not finish within {self.timeout:.0f}s",
                    retryable=True,
                )
            await asyncio.sleep(self.poll_interval)
            task_payload = await self._rpc(METHOD_TASKS_GET, {"id": task.id})
            task = Task.from_dict(task_payload)
        return self._result_from_task(task)

    @staticmethod
    def _result_from_task(task: Task) -> SendResult:
        if task.state in {TaskState.FAILED, TaskState.CANCELED}:
            return SendResult(
                ok=False,
                message_id=task.id,
                error=task.result_text() or f"a2a: task {task.state.value}",
            )
        return SendResult(ok=True, message_id=task.id)

    async def _send_streaming(self, params: dict[str, Any]) -> SendResult:
        payload = {
            "jsonrpc": "2.0",
            "id": new_message_id(),
            "method": METHOD_STREAM,
            "params": params,
        }
        task_id = ""
        state = TaskState.WORKING
        reply = ""
        async with self._client.stream(
            "POST", self._stream_url, json=payload, headers=self._headers()
        ) as response:
            if response.status_code == 401:
                raise A2AProtocolError("unauthorized", ERR_UNAUTHORIZED)
            if response.status_code >= 400:
                raise A2AProtocolError(f"stream returned HTTP {response.status_code}")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    frame = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if frame.get("error"):
                    error = frame["error"]
                    raise A2AProtocolError(
                        str(error.get("message") or "stream error"), int(error.get("code") or 0)
                    )
                result = frame.get("result") or {}
                event = result.get("event")
                if event == "task":
                    task_id = str((result.get("task") or {}).get("id") or task_id)
                elif event == "artifact-update":
                    for part in (result.get("artifact") or {}).get("parts") or []:
                        if isinstance(part, dict) and part.get("text"):
                            reply += str(part["text"])
                elif event == "status-update":
                    status = result.get("status") or {}
                    try:
                        state = TaskState(str(status.get("state") or state.value))
                    except ValueError:
                        pass
                    task_id = str(result.get("taskId") or task_id)
                    message = status.get("message") or {}
                    text_parts = [
                        str(part.get("text") or "")
                        for part in (message.get("parts") or [])
                        if isinstance(part, dict)
                    ]
                    if any(text_parts):
                        reply = "\n".join(part for part in text_parts if part)
                if result.get("final"):
                    break
        if state in {TaskState.FAILED, TaskState.CANCELED}:
            return SendResult(
                ok=False, message_id=task_id, error=reply or f"a2a: task {state.value}"
            )
        return SendResult(ok=True, message_id=task_id)

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": new_message_id(),
            "method": method,
            "params": params,
        }
        response = await self._client.post(self._rpc_url, json=payload, headers=self._headers())
        if response.status_code == 401:
            raise A2AProtocolError("unauthorized", ERR_UNAUTHORIZED)
        if response.status_code >= 400:
            retryable = response.status_code in (408, 425, 429) or response.status_code >= 500
            raise A2AProtocolError(
                f"HTTP {response.status_code}", retryable=retryable
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise A2AProtocolError("response is not JSON") from exc
        if isinstance(data, dict) and data.get("error"):
            error = data["error"]
            raise A2AProtocolError(
                str(error.get("message") or "json-rpc error"),
                int(error.get("code") or 0),
                error.get("data"),
            )
        result = data.get("result") if isinstance(data, dict) else None
        return result if isinstance(result, dict) else {}

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self.bearer_token:
            headers["authorization"] = f"Bearer {self.bearer_token}"
        return headers

    # -- introspection -------------------------------------------------------

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        if self.card is None:
            return {"name": str(chat_id), "type": "dm"}
        return {"name": self.card.name, "type": "dm", "url": self.card.url}

    def build_event(
        self, task: Task, text: str, *, message_id: str = "", peer: str = ""
    ) -> MessageEvent:
        """Normalize an inbound peer message for the gateway dispatcher."""
        event_id = message_id or task.metadata.get("last_message_id") or task.id
        sender = peer or str(task.metadata.get("peer") or "a2a-peer")
        raw = {"task": task.to_dict(), "peer": sender}
        return MessageEvent(
            channel=self.name,
            account=self.account,
            event_id=str(event_id),
            chat_id=task.context_id,
            sender_id=sender,
            text=text,
            sender_name=sender,
            sender_is_bot=True,
            thread_id=task.context_id,
            raw=raw,
            **causality_fields(raw, self.name, str(event_id)),
        )


__all__ = [
    "A2AAdapter",
    "A2AProtocolError",
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "DEFAULT_TIMEOUT",
    "MAX_REPLY_MESSAGES",
]
