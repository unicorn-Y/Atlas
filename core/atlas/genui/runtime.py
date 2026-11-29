"""High-level Gen UI runtime shared by the HTTP router and tests.

``GenUiRuntime`` ties together reference projection, workspace-scoped document
loading, sandbox assembly, widget state and model-context selection.  The
router is intentionally a thin transport over this object.
"""

from __future__ import annotations

from typing import Any

from .contract import (
    GEN_UI_CONTEXT_MAX_BYTES,
    GEN_UI_INLINE_DEFAULT_HEIGHT,
    GEN_UI_INLINE_MAX_HEIGHT,
    GenUiDocument,
    GenUiReference,
)
from .documents import (
    build_export_document,
    build_sandbox_document,
    export_filename,
    resolve_gen_ui_document,
)
from .references import project_to_dicts, strip_gen_ui_references
from .state import GenUiStateStore


class GenUiRuntime:
    """One process-wide Gen UI capability; stateless apart from the state store."""

    def __init__(self, state_store: GenUiStateStore | None = None) -> None:
        self.state = state_store or GenUiStateStore()

    # -- projection -----------------------------------------------------
    def project(self, text: str, completed: bool = True) -> list[dict[str, object]]:
        return project_to_dicts(text, completed)

    def strip(self, text: str, completed: bool = True) -> str:
        return strip_gen_ui_references(text, completed)

    # -- documents ------------------------------------------------------
    def resolve(
        self,
        workspace_path: str,
        session_id: str,
        reference: GenUiReference | str,
        workspace_identity: str | None = None,
        dark: bool = False,
    ) -> dict[str, Any]:
        reference_obj = (
            reference
            if isinstance(reference, GenUiReference)
            else GenUiReference(path=str(reference))
        )
        document: GenUiDocument = resolve_gen_ui_document(workspace_path, reference_obj)
        state = self.state.get(workspace_path, session_id, document.path, workspace_identity)
        widget_state = (
            {
                "modelContent": state.get("modelContent"),
                "privateContent": state.get("privateContent"),
            }
            if state
            else {"modelContent": None, "privateContent": None}
        )
        title = reference_obj.title or _title_for(document.path)
        sandbox = build_sandbox_document(
            document.html,
            title=title,
            state=widget_state,
            dark=dark,
        )
        return {
            "reference": {
                **reference_obj.as_dict(),
                "title": title,
            },
            "path": document.path,
            "title": title,
            "html": document.html,
            "sandboxHtml": sandbox,
            "state": widget_state,
            "size": document.size,
            "height": {
                "default": GEN_UI_INLINE_DEFAULT_HEIGHT,
                "max": GEN_UI_INLINE_MAX_HEIGHT,
            },
        }

    def export(self, workspace_path: str, reference: GenUiReference | str) -> dict[str, str]:
        reference_obj = (
            reference
            if isinstance(reference, GenUiReference)
            else GenUiReference(path=str(reference))
        )
        document = resolve_gen_ui_document(workspace_path, reference_obj)
        title = reference_obj.title or _title_for(document.path)
        return {
            "filename": export_filename(reference_obj.title or "", document.path),
            "title": title,
            "html": build_export_document(document.html, title),
        }

    # -- state ----------------------------------------------------------
    def get_state(
        self,
        workspace_path: str,
        session_id: str,
        path: str,
        workspace_identity: str | None = None,
    ) -> dict[str, Any] | None:
        return self.state.get(workspace_path, session_id, path, workspace_identity)

    def set_state(
        self,
        workspace_path: str,
        session_id: str,
        path: str,
        state: Any,
        workspace_identity: str | None = None,
    ) -> dict[str, Any]:
        return self.state.set(workspace_path, session_id, path, state, workspace_identity)

    def list_states(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.state.list(workspace_path, session_id, workspace_identity)

    def model_context(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.state.model_context(workspace_path, session_id, workspace_identity)


def build_gen_ui_model_context(
    workspace_path: str | None,
    session_id: str | None,
    workspace_identity: str | None = None,
) -> str:
    """Bounded system-prompt block carrying saved page state into the next turn.

    ZCode injects ``modelContent`` from in-conversation visualisations so a
    follow-up request ("也把 2024 年加上") can honour the user's tweaks without
    the user restating them. Nothing is injected when no page saved state, the
    workspace is remote, or the session id is absent.
    """

    workspace = str(workspace_path or "").strip()
    session = str(session_id or "").strip()
    if not workspace or not session or workspace.startswith("ssh://"):
        return ""
    try:
        entries = get_gen_ui_runtime().model_context(workspace, session, workspace_identity)
    except Exception:  # noqa: BLE001 - page state must never break a turn
        return ""
    if not entries:
        return ""
    import json

    lines = [
        "以下是在本次会话中用户调整过的 Gen UI 可视化页面状态（modelContent）。"
        "如果本轮需要更新同一可视化，请沿用同一路径并保留用户未要求改变的字段。"
        "不要凭空编造未列出的状态。",
    ]
    budget = GEN_UI_CONTEXT_MAX_BYTES
    for entry in entries:
        try:
            encoded = json.dumps(entry.get("state"), ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            continue
        line = f"- {entry.get('path')}: {encoded}"
        if len((line + "\n").encode("utf-8")) > budget:
            break
        budget -= len((line + "\n").encode("utf-8"))
        lines.append(line)
    return "\n".join(lines)


def _title_for(path: str) -> str:
    from pathlib import Path

    stem = Path(path).stem
    title = " ".join(
        part.capitalize() for part in stem.replace("_", "-").split("-") if part
    )
    return title or "Visualization"


_DEFAULT_RUNTIME: GenUiRuntime | None = None


def get_gen_ui_runtime() -> GenUiRuntime:
    """Process-wide instance; state root is resolved lazily from DATA_ROOT."""

    global _DEFAULT_RUNTIME
    if _DEFAULT_RUNTIME is None:
        _DEFAULT_RUNTIME = GenUiRuntime()
    return _DEFAULT_RUNTIME
