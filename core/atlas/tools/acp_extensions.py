"""ACP extensions Atlas keeps beside its app-server adapter.

Two things live here, both deliberately outside the generic tool registry:

* **Edit approval** — an :class:`EditApprovalGuard` binds to one ACP run through
  a :class:`contextvars.ContextVar`. CLI, gateway and app-server sessions never
  set it, so they bypass this guard entirely and keep their own policies.
  Sensitive targets (``.env``, private keys, credential files) are never
  auto-approved; with no requester bound they fail closed.
* **Wire helpers** — the ``usage_update`` session update, ``elicitation/create``
  form support detection, and the permission-card fallback for clients that do
  not advertise form elicitation.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MODE = "default"

#: ACP edit mode -> Atlas edit-approval policy.
ACP_EDIT_POLICY: dict[str, str] = {
    "default": "ask",
    "accept_edits": "workspace_session",
    "dont_ask": "session",
}

#: Wire list for ``session/set_mode`` responses (ACP mode descriptor shape).
MODES: tuple[dict[str, str], ...] = (
    {"id": "default", "name": "Default", "description": "Ask before edits."},
    {"id": "accept_edits", "name": "Accept Edits",
     "description": "Auto-allow edits inside the workspace; still ask for sensitive paths."},
    {"id": "dont_ask", "name": "Don't Ask",
     "description": "Auto-allow edits for this session except sensitive paths."},
)

EDIT_POLICY_ASK = "ask"
EDIT_POLICY_WORKSPACE = "workspace_session"
EDIT_POLICY_SESSION = "session"

#: File and directory names whose edits always require an explicit answer.
SENSITIVE_AUTO_APPROVE_NAMES = frozenset({
    ".env", ".env.local", ".env.production", ".npmrc", ".pypirc", "credentials.json",
    "id_rsa", "id_ed25519",
})
SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".git"})

ELICITATION_METHOD = "elicitation/create"
SKIP_OPTION = "skip"


def edit_policy_for_mode(mode: str | None) -> str:
    return ACP_EDIT_POLICY.get(str(mode or "").strip().lower(), EDIT_POLICY_ASK)


def modes_payload() -> list[dict[str, str]]:
    return [dict(item) for item in MODES]


# ---------------------------------------------------------------------------
# Edit proposals
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EditProposal:
    """A proposed single-file edit that can be shown to an ACP client."""

    tool_name: str
    path: str
    old_text: str | None
    new_text: str
    arguments: dict[str, Any]
    #: Every file the edit touches; ``path`` may be a joined display string for
    #: multi-file patches, so checks must run over ``paths``.
    paths: tuple[str, ...] = ()


EditApprovalRequester = Callable[[EditProposal], bool]

_EDIT_APPROVAL_REQUESTER: ContextVar[EditApprovalRequester | None] = ContextVar(
    "ATLAS_ACP_EDIT_APPROVAL_REQUESTER", default=None,
)
_EDIT_GUARD: ContextVar[EditApprovalGuard | None] = ContextVar(
    "ATLAS_ACP_EDIT_GUARD", default=None,
)


def set_edit_approval_requester(requester: EditApprovalRequester | None) -> Token:
    """Bind an ACP edit approval requester for the current context only."""
    return _EDIT_APPROVAL_REQUESTER.set(requester)


def reset_edit_approval_requester(token: Token) -> None:
    _EDIT_APPROVAL_REQUESTER.reset(token)


def current_edit_approval_requester() -> EditApprovalRequester | None:
    return _EDIT_APPROVAL_REQUESTER.get()


def set_edit_guard(guard: EditApprovalGuard | None) -> Token:
    """Bind the guard for one ACP run; reset it in the same task's ``finally``."""
    return _EDIT_GUARD.set(guard)


def reset_edit_guard(token: Token) -> None:
    _EDIT_GUARD.reset(token)


def current_edit_guard() -> EditApprovalGuard | None:
    return _EDIT_GUARD.get()


def _read_text_if_exists(path: str) -> str | None:
    candidate = Path(path).expanduser()
    try:
        if candidate.is_file():
            if candidate.stat().st_size > 2 * 1024 * 1024:
                return None
            return candidate.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    return None


def _resolve_path(value: Any, workspace: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = Path(value).expanduser()
    if not candidate.is_absolute() and workspace:
        candidate = Path(workspace).expanduser() / candidate
    return str(candidate)


_V4A_FILE_PREFIXES = ("*** Update File:", "*** Add File:", "*** Delete File:")


def extract_patch_paths(patch_body: str) -> list[str]:
    """Paths from a Codex-style multi-file patch body."""
    paths: list[str] = []
    for line in patch_body.splitlines():
        stripped = line.strip()
        for marker in _V4A_FILE_PREFIXES:
            if stripped.startswith(marker):
                candidate = stripped[len(marker):].strip()
                if candidate:
                    paths.append(candidate)
                break
        if stripped.startswith("*** Move File:"):
            remainder = stripped[len("*** Move File:"):]
            paths.extend(half.strip() for half in remainder.split("->", 1) if half.strip())
        elif stripped.startswith("*** Move to:"):
            candidate = stripped[len("*** Move to:"):].strip()
            if candidate:
                paths.append(candidate)
    return paths


_EDIT_TOOL_NAMES = frozenset({
    "write_file", "write", "patch", "apply_patch", "local_edit", "edit", "local_file",
})


def build_edit_proposal(
    tool_name: str, arguments: Any, workspace: str = "",
) -> EditProposal | None:
    """Proposal for supported file-mutating calls; None when args are incomplete."""
    if tool_name not in _EDIT_TOOL_NAMES or not isinstance(arguments, dict):
        return None
    if tool_name == "local_file":
        if arguments.get("action") not in {"write", "append"}:
            return None
        path = _resolve_path(arguments.get("path"), workspace)
        content = arguments.get("content")
        if path is None or not isinstance(content, str):
            return None
        return EditProposal(tool_name, path, _read_text_if_exists(path), content,
                            dict(arguments), (path,))
    if tool_name in {"write_file", "write"}:
        path = _resolve_path(arguments.get("path"), workspace)
        content = arguments.get("content")
        if path is None or not isinstance(content, str):
            return None
        return EditProposal(tool_name, path, _read_text_if_exists(path), content,
                            dict(arguments), (path,))
    # patch / apply_patch / local_edit / edit
    patch_body = arguments.get("patch")
    if isinstance(patch_body, str) and patch_body:
        resolved = [_resolve_path(item, workspace) for item in extract_patch_paths(patch_body)]
        resolved = [item for item in resolved if item]
        if resolved:
            single = len(resolved) == 1
            return EditProposal(
                tool_name, resolved[0] if single else ", ".join(resolved),
                _read_text_if_exists(resolved[0]) if single else None,
                patch_body, dict(arguments), tuple(resolved),
            )
    path = _resolve_path(arguments.get("path"), workspace)
    new_text = arguments.get("new_string")
    if path is None or not isinstance(new_text, str):
        return None
    return EditProposal(tool_name, path, _read_text_if_exists(path), new_text,
                        dict(arguments), (path,))


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


def _path_is_sensitive(candidate: Path) -> bool:
    lowered = {part.lower() for part in candidate.parts}
    if lowered & SENSITIVE_DIR_NAMES:
        return True
    name = candidate.name.lower()
    return name in SENSITIVE_AUTO_APPROVE_NAMES or name.startswith(".env.")


def is_sensitive_path(path: str) -> bool:
    """Whether the literal path or its symlink-resolved target is sensitive.

    The literal check keeps a ``.git`` component whose symlink points at a
    harmless directory; the resolved check catches ``notes.txt ->
    ~/.ssh/authorized_keys``. Unresolvable paths fail closed (sensitive).
    """
    expanded = Path(str(path)).expanduser()
    if _path_is_sensitive(expanded):
        return True
    try:
        return _path_is_sensitive(expanded.resolve(strict=False))
    except (OSError, RuntimeError):
        return True


class EditApprovalGuard:
    """Three-valued edit gate for one ACP run.

    ``approve`` returns ``True`` (allow), ``False`` (deny) or ``None`` ("no ACP
    decision — the caller's own approval flow decides"). Auto-allow applies only
    to non-sensitive paths; sensitive paths always go to the requester, and a
    guard invoked without a requester refuses them rather than allowing them.
    ``defer_ask=True`` is used by the app-server adapter, whose own
    ``session/request_permission`` card *is* the ask channel: there ``None``
    means "ask the client", never "allow".
    """

    def __init__(
        self, workspace: str, mode: str = DEFAULT_MODE,
        requester: EditApprovalRequester | None = None, *, defer_ask: bool = False,
    ) -> None:
        self.workspace = str(workspace or "")
        self.mode = str(mode or DEFAULT_MODE).strip().lower()
        self.requester = requester
        self.defer_ask = bool(defer_ask)

    @property
    def policy(self) -> str:
        return edit_policy_for_mode(self.mode)

    def _inside_workspace(self, paths: tuple[str, ...]) -> bool:
        if not self.workspace:
            return False
        try:
            root = Path(self.workspace).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        for candidate in paths:
            try:
                resolved = Path(candidate).expanduser().resolve(strict=False)
            except (OSError, RuntimeError):
                return False
            if not resolved.is_relative_to(root):
                return False
        return True

    def approve(self, proposal: EditProposal) -> bool | None:
        paths = proposal.paths or (proposal.path,)
        sensitive = any(is_sensitive_path(item) for item in paths)
        requester = (
            self.requester if self.requester is not None
            else current_edit_approval_requester()
        )
        if not sensitive:
            if self.policy == EDIT_POLICY_SESSION:
                return True
            if self.policy == EDIT_POLICY_WORKSPACE and self._inside_workspace(paths):
                return True
        if requester is not None:
            try:
                return bool(requester(proposal))
            except Exception as exc:  # noqa: BLE001 - a failing requester must deny, not allow
                logger.warning("ACP edit approval requester failed: %s", exc)
                return False
        if sensitive:
            return None if self.defer_ask else False
        return None


# ---------------------------------------------------------------------------
# usage_update
# ---------------------------------------------------------------------------


def build_usage_update(context_window: Any, used_tokens: Any) -> dict[str, Any] | None:
    """``usage_update`` for an ACP context indicator; None without a real window."""
    try:
        size = int(context_window or 0)
    except (TypeError, ValueError):
        return None
    if size <= 0:
        return None
    try:
        used = int(used_tokens or 0)
    except (TypeError, ValueError):
        used = 0
    return {"sessionUpdate": "usage_update", "size": size, "used": max(used, 0)}


# ---------------------------------------------------------------------------
# Elicitation
# ---------------------------------------------------------------------------


def client_supports_form_elicitation(initialize_params: Any) -> bool:
    """Whether the client advertised ``elicitation.form`` in ``initialize``.

    ACP marks an elicitation mode supported by presence alone (``"form": {}``),
    under v1 ``clientCapabilities`` or v2 ``capabilities``. Read from the raw
    params: the pinned SDK's typed model drops the field.
    """
    if not isinstance(initialize_params, dict):
        return False
    for key in ("clientCapabilities", "capabilities"):
        capabilities = initialize_params.get(key)
        elicitation = capabilities.get("elicitation") if isinstance(capabilities, dict) else None
        if isinstance(elicitation, dict) and elicitation.get("form") is not None:
            return True
    return False


def build_elicitation_form(
    session_id: str, prompt: str, choices: list[str] | None = None,
    multi_select: bool = False,
) -> dict[str, Any]:
    offered = [str(item) for item in (choices or [])]
    schema: dict[str, Any] = {"type": "string"}
    if offered:
        schema = {"type": "string", "enum": offered}
        if multi_select:
            schema = {"type": "array", "items": schema}
    return {
        "sessionId": session_id,
        "mode": "form",
        "message": str(prompt),
        "requestedSchema": {
            "type": "object",
            "properties": {"answer": schema},
            "required": ["answer"],
        },
    }


def elicited_answer(response: Any) -> str | None:
    """Accept -> answer (multi-select as a JSON array string); decline/cancel ->
    ``""`` (the skip every surface sends); anything else -> None (not answered)."""
    if not isinstance(response, dict) or response.get("action") not in {
        "accept", "decline", "cancel",
    }:
        return None
    if response["action"] != "accept":
        return ""
    content = response.get("content")
    value = content.get("answer") if isinstance(content, dict) else None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return json.dumps(value, ensure_ascii=False)
    return value if isinstance(value, str) else None


def build_permission_fallback(
    session_id: str, prompt: str, choices: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """``(params, option_id -> answer)`` for a ``session/request_permission`` card.

    One option per offered choice plus a trailing Skip; the client's selected
    option id maps back to the exact answer string the tool receives.
    """
    offered = [str(item) for item in (choices or [])]
    options = [
        {"optionId": f"choice-{index}", "kind": "allow_once", "name": choice}
        for index, choice in enumerate(offered)
    ]
    options.append({"optionId": SKIP_OPTION, "kind": "reject_once", "name": "Skip"})
    answers = {f"choice-{index}": choice for index, choice in enumerate(offered)}
    answers[SKIP_OPTION] = ""
    params = {
        "sessionId": session_id,
        "toolCall": {
            "toolCallId": f"question-{uuid.uuid4().hex}",
            "title": str(prompt),
            "kind": "other",
            "status": "pending",
            "content": [{"type": "content", "content": {"type": "text", "text": str(prompt)}}],
            "rawInput": {"question": str(prompt), "choices": offered},
        },
        "options": options,
    }
    return params, answers
