"""Runtime chat WebSocket protocol, bound to each FastAPI app's services."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.runtime import RunState
from atlas.api.ws_protocol import validate as validate_frame
from atlas.approval_policy import grant as grant_approval_permission

router = APIRouter()


@router.get("/api/runtime/runs/{run_id}/events")
async def page_run_events(
    run_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    after_sequence: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, object]:
    """Read a bounded event page for repairing a live WebSocket sequence gap."""
    run = services.runtime_mgr.runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run state is no longer available")
    async with run.event_lock:
        events = [event for event in run.events if int(event.get("sequence", 0)) > after_sequence]
        page = events[:limit]
        cursor = max((int(event.get("sequence", 0)) for event in run.events), default=0)
        header = run.events[:1]
        tail = run.events[-10:]
        return {
            "events": page,
            "next_cursor": int(page[-1]["sequence"]) if page else after_sequence,
            "cursor": cursor,
            "header": header,
            "tail": tail,
            "projection_baseline": {"run_id": run_id, "sequence": cursor},
            "has_more": bool(page and int(page[-1]["sequence"]) < cursor),
        }


@router.websocket("/ws/chat")
async def ws_chat(
    ws: WebSocket, services: Annotated[AppServices, Depends(get_app_services)],
) -> None:
    """Runtime Event Protocol 1.2 WebSocket endpoint.

    Client sends:
        {"type": "run.start", "run_id": "...", "content": "...",
         "conversation_id": "...", "model": "..."}
        {"type": "resume", "run_id": "...", "after_sequence": N}
        {"type": "run.cancel", "run_id": "..."}
        {"type": "run.pause", "run_id": "..."}
        {"type": "run.resume", "run_id": "..."}
        {"type": "run.background", "run_id": "..."}
        {"type": "run.foreground", "run_id": "..."}
        {"type": "approval.response", "event_id": "...", "choice": "allow"|"deny"}
        {"type": "input.response", "event_id": "...", "value": "..."}
        {"type": "subtask.message", "subtask_id": "...", "text": "..."}

    Server sends:
        {"type": "agent_event", "run_id": "...", "event_id": "...", "sequence": N,
         "timestamp": "...", "event": "<event_type>", "data": {...}}

    Event types: run.started, run.status, run.phase, message.delta,
    message.completed, tool.started, tool.completed, approval.required,
    approval.responded, artifact.updated, run.paused, run.resumed,
    run.completed, run.failed, run.cancelled
    """
    conn_id = str(uuid.uuid4())
    await services.runtime_mgr.connect(ws, conn_id)

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                # A malformed frame is the client's bug, not a reason to drop the
                # run socket: answer on the protocol channel and keep listening.
                await ws.send_text(json.dumps({
                    "type": "protocol.error",
                    "error": f"frame is not valid JSON: {exc.msg}",
                }, ensure_ascii=False))
                continue
            msg_type = data.get("type", "")
            # Validate before dispatch so a malformed frame is answered with the
            # field that is wrong, instead of being silently ignored (unknown
            # type) or surfacing later as a KeyError inside a handler.
            payload, protocol_error = validate_frame(data)
            if protocol_error is not None:
                await ws.send_text(json.dumps({
                    "type": "protocol.error", "error": protocol_error,
                }, ensure_ascii=False))
                continue
            data = payload
            msg_type = data.get("type", "")

            if msg_type == "run.start":
                try:
                    await services.runtime_start_handler(conn_id, data, services.runtime_mgr)
                except (ValueError, HTTPException) as exc:
                    # _handle_run_start raises these for an invalid config
                    # override / resume target / size cap. Letting them escape
                    # killed the WebSocket, so the client never learned why the
                    # run did not start.
                    run_id = str(data.get("run_id") or "")
                    invalid = RunState(
                        run_id, str(data.get("conversation_id") or ""),
                        str(data.get("model") or ""),
                    )
                    invalid.status = "failed"
                    detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                    await services.runtime_mgr.send(conn_id, invalid.next_envelope("run.failed", {
                        "category": "validation", "detail": str(detail),
                    }))

            elif msg_type == "resume":
                await services.runtime_resume_handler(conn_id, data, services.runtime_mgr)

            elif msg_type == "rules.trust":
                await services.rules_trust_handler(conn_id, data, services.runtime_mgr)

            elif msg_type == "run.cancel":
                run_id = data.get("run_id", "")
                run = services.runtime_mgr.runs.get(run_id)
                if run and run.status not in ("completed", "failed", "cancelled"):
                    run.cancel_event.set()
                    if run.trust_future is not None and not run.trust_future.done():
                        run.trust_future.set_result(False)
                    # The run's event pump observes cancel_event and cancels the
                    # model worker itself, then drains attempt rollback events.
                    # Cancelling the outer task here can close the async-generator
                    # chain before those rollback events reach the WebSocket.
                    if run.task is not None:
                        await asyncio.gather(run.task, return_exceptions=True)
                    if not any(event.get("event") in (
                        "run.completed", "run.failed", "run.cancelled",
                    ) for event in run.events):
                        run.status = "cancelled"
                        await services.runtime_mgr.send_run(
                            run, run.next_envelope("run.cancelled", {}), conn_id,
                        )

            elif msg_type == "run.steer":
                run_id = str(data.get("run_id", ""))
                run = services.runtime_mgr.runs.get(run_id)
                if not run:
                    rejected = RunState(run_id, "", "")
                    await services.runtime_mgr.send(conn_id, rejected.next_envelope(
                        "run.steer.rejected", {"reason": "run_not_active"},
                    ))
                else:
                    if data.get("inject") is True or "lane" in data:
                        from atlas.api.run_drive import _inject_run_message

                        reason, _inbox_event_id = await _inject_run_message(run, data)
                    else:
                        from atlas.engine.steer_dispatch import queue_run_steer

                        reason = queue_run_steer(run, data)
                    if reason:
                        rejected = RunState(run_id, "", "")
                        await services.runtime_mgr.send(conn_id, rejected.next_envelope(
                            "run.steer.rejected", {"reason": reason},
                        ))

            elif msg_type == "subtask.message":
                run_id = str(data.get("run_id", ""))
                subtask_id = str(data.get("subtask_id", ""))
                # validate() normalises ``text`` onto the canonical ``content``.
                text = data.get("content") if isinstance(data.get("content"), str) else data.get("text")
                run = services.runtime_mgr.runs.get(run_id)
                delegation = getattr(services.orchestrator, "_delegation", None)
                service = delegation if services.orchestrator else None
                if (run is None or service is None or not isinstance(text, str)
                        or not service.steer_subtask(subtask_id, text)):
                    # Report every refusal, including the ``run is None`` case: the
                    # renderer correlates on ``data.subtask_id`` and would otherwise
                    # show its optimistic 「已发送补充要求」 forever, because
                    # steerSubtask() here returns True before the outcome is known.
                    if run is None:
                        reason = "run_not_active"
                    elif service is None:
                        reason = "orchestrator_unavailable"
                    elif not isinstance(text, str):
                        reason = "invalid_content"
                    else:
                        reason = "subtask_not_active"
                    if run is not None:
                        await services.runtime_mgr.send_run(run, run.next_envelope(
                            "subtask.steer_rejected",
                            {"subtask_id": subtask_id, "reason": reason},
                        ), conn_id)
                    else:
                        # No run to address and nothing to persist: reply on the
                        # connection that asked, using a throwaway envelope.
                        rejected = RunState(run_id, "", "")
                        await services.runtime_mgr.send(conn_id, rejected.next_envelope(
                            "subtask.steer_rejected",
                            {"subtask_id": subtask_id, "reason": reason},
                        ))
                else:
                    await services.runtime_mgr.send_run(run, run.next_envelope(
                        "subtask.steered", {"subtask_id": subtask_id, "text": text.strip()},
                    ), conn_id)

            elif msg_type == "input.response":
                event_id = str(data.get("event_id", ""))
                # ``value`` is canonical; validate() copies ``text``/``answers``
                # onto it so older clients keep working.
                answer = data.get("value")
                for run in services.runtime_mgr.runs.values():
                    future = run.input_futures.pop(event_id, None)
                    if future and not future.done():
                        future.set_result(str(answer if answer is not None else ""))
                        break

            elif msg_type == "run.plan.approve":
                run = services.runtime_mgr.runs.get(str(data.get("run_id", "")))
                if not (run and run.status == "waiting" and run.plan_future
                        and not run.plan_future.done()):
                    continue
                event_id = data.get("event_id")
                if event_id is not None and str(event_id) != f"plan:{run.run_id}":
                    # A stale card from an earlier plan must not settle this one.
                    continue
                action = str(data.get("action") or "approve").strip().lower()
                if action in {"reject", "deny", "cancel"}:
                    action = "reject"
                elif action in {"approve", "edit", "accept"}:
                    # "edit" means apply the edited plan and execute it, which is
                    # the same continuation as approve with edits.
                    action = "approve"
                else:
                    action = "reject"
                edits_value = data.get("edits")
                edits = edits_value if isinstance(edits_value, str) else str(edits_value or "")
                feedback_value = data.get("feedback")
                feedback = (
                    feedback_value if isinstance(feedback_value, str)
                    else str(feedback_value or "")
                )
                run.plan_future.set_result({
                    "action": action, "edits": edits, "feedback": feedback,
                    "plan": data.get("plan"),
                })

            elif msg_type == "run.pause":
                run_id = data.get("run_id", "")
                run = services.runtime_mgr.runs.get(run_id)
                if run and run.status == "running":
                    run.pause_event.clear()
                    run.status = "paused"
                    env = run.next_envelope("run.paused", {"status": "paused"})
                    await services.runtime_mgr.persist_run(run)
                    await services.runtime_mgr.send(conn_id, env)

            elif msg_type == "run.resume":
                run_id = data.get("run_id", "")
                run = services.runtime_mgr.runs.get(run_id)
                if run and run.status == "paused":
                    run.pause_event.set()
                    run.status = "running"
                    env = run.next_envelope("run.resumed", {"status": "running"})
                    await services.runtime_mgr.persist_run(run)
                    await services.runtime_mgr.send(conn_id, env)

            elif msg_type in {"run.background", "run.foreground"}:
                run = services.runtime_mgr.runs.get(str(data.get("run_id", "")))
                if run and run.status not in {"completed", "failed", "cancelled"}:
                    run.background = msg_type == "run.background"
                    env = run.next_envelope("run.background", {"background": run.background})
                    await services.runtime_mgr.persist_run(run)
                    await services.runtime_mgr.send(conn_id, env)

            elif msg_type == "approval.response":
                event_id = str(data.get("event_id", ""))
                requested_choice = str(data.get("choice", "deny"))
                reason = data.get("reason")
                reason = str(reason).strip()[:1000] if reason is not None else ""
                if requested_choice == "allow":  # protocol 1.2 compatibility
                    requested_choice = "allow_once"
                # Locate the run that presented this approval. The context is
                # recorded even when the ApprovalService owns the waiter, so it
                # is the stable locator; the legacy future is a fallback only.
                owner_run = next(
                    (run for run in services.runtime_mgr.runs.values()
                     if event_id in run.approval_contexts),
                    None,
                )
                if owner_run is None:
                    # Desktop clients historically answer with the runtime
                    # envelope id (``<run_id>:<sequence>``) rather than the
                    # approval id carried in ``data.approval_id``. Resolve that
                    # envelope back to the ask the tool gate registered; without
                    # this the answer would settle nothing and the card would
                    # wait for its timeout.
                    owner_run = next(
                        (run for run in services.runtime_mgr.runs.values()
                         if any(
                             env.get("event") == "approval.required"
                             and str(env.get("event_id") or "") == event_id
                             for env in run.events[-200:]
                         )),
                        None,
                    )
                    if owner_run is not None:
                        for env in reversed(owner_run.events[-200:]):
                            if (env.get("event") != "approval.required"
                                    or str(env.get("event_id") or "") != event_id):
                                continue
                            payload = env.get("data") if isinstance(env.get("data"), dict) else {}
                            resolved = str(payload.get("approval_id") or payload.get("event_id") or "")
                            if resolved:
                                event_id = resolved
                            break
                if owner_run is None:
                    owner_run = next(
                        (run for run in services.runtime_mgr.runs.values()
                         if event_id in run.approval_futures),
                        None,
                    )
                context = owner_run.approval_contexts.get(event_id, {}) if owner_run else {}
                permission = context.get("permission_scope")
                service = getattr(services, "approval_service", None)
                service_request = (
                    service.find_pending_by_call_id(event_id)
                    if service is not None else None
                )
                choice = requested_choice
                if choice == "allow_always":
                    if context.get("allow_always_available") and permission:
                        try:
                            await asyncio.to_thread(grant_approval_permission, permission)
                        except (OSError, ValueError):
                            if service_request is None:
                                choice = "deny"
                                reason = "始终允许无法安全保存，操作未执行。"
                    elif service_request is None:
                        choice = "deny"
                        reason = "此请求没有可安全持久化的权限范围，操作未执行。"
                    # With the service owning the ask, "always" is still a valid
                    # session-scoped answer even when no persisted permission
                    # scope exists: the grant is bounded to tool + path prefix.
                if choice in {"allow_once", "allow_always", "allow_session"}:
                    allowed = True
                elif choice == "deny":
                    reason = reason or "用户拒绝了此操作。"
                    allowed = False
                else:
                    # Unknown choices fail closed and preserve the reason in the execution result.
                    choice = "deny"
                    reason = "无法识别的审批选择，操作未执行。"
                    allowed = False

                if service_request is not None:
                    decision = (
                        "allow" if choice == "allow_once"
                        else "allow_session" if choice in {"allow_always", "allow_session"}
                        else "deny"
                    )
                    try:
                        await service.decide(
                            service_request.id, decision, actor="user", source="ws",
                            reason=reason or None,
                        )
                    except (KeyError, ValueError, TypeError, RuntimeError, OSError, AttributeError):
                        # A concurrent timeout/cancel may have settled the ask
                        # between lookup and decision. The audit trail already
                        # records the first settlement; the legacy future below
                        # still receives this answer when one is waiting.
                        pass

                fut = owner_run.approval_futures.pop(event_id, None) if owner_run else None
                if fut is not None and not fut.done():
                    fut.set_result("allow" if allowed else f"deny:{reason}")
                if owner_run is None:
                    # A service-only ask (no live run) was settled above; there
                    # is no run event stream to echo it on.
                    continue
                response_data: dict[str, object] = {
                    "event_id": event_id, "choice": choice,
                    "approval_id": event_id,
                }
                if reason:
                    response_data["reason"] = reason
                if permission is not None:
                    response_data["permission_scope"] = permission
                if service_request is not None:
                    response_data["session_scoped"] = choice in {
                        "allow_always", "allow_session",
                    }
                env = owner_run.next_envelope("approval.responded", response_data)
                await services.runtime_mgr.persist_run(owner_run)
                await services.runtime_mgr.send(conn_id, env)
                # No ``break`` here: answering one approval must not close the
                # socket. The client keeps the run, can answer the next card and
                # receives subsequent events on the same connection.

    except WebSocketDisconnect:
        pass
    finally:
        services.runtime_mgr.disconnect(conn_id)
