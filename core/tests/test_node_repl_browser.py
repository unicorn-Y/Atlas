"""Node REPL browser facade: ``agent.browsers`` and fresh-kernel-per-call."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atlas.tools import node_repl_browser as browser_module
from atlas.tools.node_repl_browser import (
    BrowserBridgeError,
    LocalBrowserBridge,
    MemoryBrowserBackend,
    NullBrowserBridge,
)
from atlas.tools.node_repl import NodeReplManager


def _probe_node() -> tuple[bool, str]:
    from atlas.tools.node_runtime import resolve_node_runtime

    runtime = resolve_node_runtime()
    executable = runtime.executable
    if executable is None:
        return False, "Node.js is not available"
    try:
        completed = subprocess.run(
            [str(executable), "--version"], capture_output=True, text=True, timeout=8,
            check=False, creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return completed.returncode == 0, "Node.js probe failed"


_NODE_OK, _NODE_REASON = _probe_node()
requires_node = pytest.mark.skipif(not _NODE_OK, reason=_NODE_REASON)


# ---------------------------------------------------------------------------
# Local facade (no Node process)
# ---------------------------------------------------------------------------


def test_memory_backend_tabs_and_navigation_policy() -> None:
    bridge = LocalBrowserBridge(MemoryBrowserBackend(), max_tabs=2)

    opened = bridge.call("openTab", {})
    assert opened["tab"]["url"] == "about:blank"
    tab_id = opened["tab"]["id"]

    moved = bridge.call("goto", {"tabId": tab_id, "url": "https://example.com/docs"})
    assert moved["tab"]["url"] == "https://example.com/docs"

    evaluated = bridge.call("evaluate", {"tabId": tab_id, "script": "document.title"})
    assert evaluated["tab_id"] == tab_id
    assert evaluated["script"] == "document.title"

    assert [tab["id"] for tab in bridge.call("listTabs", {})["tabs"]] == [tab_id]
    assert bridge.call("screenshot", {"tabId": tab_id})["url"].endswith("/docs")

    for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "example.com"):
        with pytest.raises(BrowserBridgeError) as captured:
            bridge.call("goto", {"tabId": tab_id, "url": bad})
        assert captured.value.code in {"BROWSER_URL_REJECTED", "browser_bridge_error"}

    bridge.call("openTab", {"url": "https://example.org"})
    with pytest.raises(BrowserBridgeError) as limited:
        bridge.call("openTab", {"url": "https://example.net"})
    assert limited.value.code == "browser_tab_limit"

    assert bridge.call("closeTab", {"tabId": tab_id}) == {"closed": tab_id}
    with pytest.raises(BrowserBridgeError) as missing:
        bridge.call("goto", {"tabId": "nope", "url": "https://example.com"})
    assert missing.value.code == "browser_tab_not_found"


def test_local_bridge_supports_async_backends() -> None:
    class AsyncBackend:
        async def list_tabs(self):
            return {"tabs": [{"id": "a1", "url": "https://example.com"}]}

    bridge = LocalBrowserBridge(AsyncBackend())
    assert bridge.call("listTabs", {})["tabs"][0]["id"] == "a1"


def test_response_cap_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_module, "MAX_RESPONSE_BYTES", 10)
    bridge = LocalBrowserBridge(MemoryBrowserBackend())
    with pytest.raises(BrowserBridgeError) as captured:
        bridge.call("listTabs", {})
    assert captured.value.code == "browser_response_too_large"


def test_null_bridge_is_fail_closed() -> None:
    with pytest.raises(BrowserBridgeError) as captured:
        NullBrowserBridge("not wired").call("listTabs", {})
    assert captured.value.code == "browser_bridge_unavailable"


def test_unknown_method_and_missing_backend_are_refused() -> None:
    with pytest.raises(BrowserBridgeError):
        LocalBrowserBridge(MemoryBrowserBackend()).call("click", {})
    with pytest.raises(BrowserBridgeError) as captured:
        LocalBrowserBridge(None).call("listTabs", {})
    assert captured.value.code == "browser_bridge_unavailable"


# ---------------------------------------------------------------------------
# Node child: agent.browsers + fresh kernel
# ---------------------------------------------------------------------------


class RecordingBridge:
    """Fake parent-side bridge that records method/params and answers locally."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params=None):
        values = dict(params or {})
        self.calls.append((method, values))
        if method == "openTab":
            return {"tab": {"id": "tab-1", "url": values.get("url")}}
        if method == "listTabs":
            return {"tabs": [{"id": "tab-1", "url": "https://example.com"}]}
        if method == "evaluate":
            return {"tab_id": values.get("tabId"), "script": values.get("script"), "result": 2}
        if method == "goto":
            return {"tab": {"id": values.get("tabId"), "url": values.get("url")}}
        if method == "closeTab":
            return {"closed": values.get("tabId")}
        if method == "screenshot":
            return {"tab_id": values.get("tabId"), "png_base64": ""}
        raise BrowserBridgeError(f"unexpected method {method}")


@pytest.fixture
def node_manager(tmp_path: Path):
    manager = NodeReplManager(workspace_root=tmp_path, default_timeout=10.0)
    try:
        yield manager
    finally:
        manager.close_all()


@requires_node
def test_agent_browsers_calls_reach_the_injected_bridge(tmp_path: Path) -> None:
    bridge = RecordingBridge()
    manager = NodeReplManager(
        workspace_root=tmp_path, default_timeout=10.0, browser_bridge=bridge,
    )
    try:
        result = manager.evaluate(
            "browser",
            """
            const opened = await agent.browsers.openTab("https://example.com");
            const listed = await agent.browsers.listTabs();
            const evaluated = await agent.browsers.evaluate(opened.tab.id, "1 + 1");
            return { opened, listed, evaluated };
            """,
        )
    finally:
        manager.close_all()

    assert result.ok is True, result.error
    assert result.bridge_calls == 3
    assert result.value["opened"]["tab"]["id"] == "tab-1"
    assert result.value["listed"]["tabs"][0]["url"] == "https://example.com"
    assert result.value["evaluated"]["result"] == 2
    assert [method for method, _ in bridge.calls] == ["openTab", "listTabs", "evaluate"]
    assert bridge.calls[0][1] == {"url": "https://example.com"}
    assert bridge.calls[2][1] == {"tabId": "tab-1", "script": "1 + 1"}


@requires_node
def test_browser_calls_fail_closed_without_a_bridge(node_manager: NodeReplManager) -> None:
    result = node_manager.evaluate(
        "browser",
        """
        try { await agent.browsers.listTabs(); return "no error"; }
        catch (error) { return "rejected: " + error.message; }
        """,
    )
    assert result.ok is True, result.error
    assert result.value.startswith("rejected:")
    assert "browser bridge" in result.value
    assert result.bridge_calls == 1


@requires_node
def test_fresh_kernel_per_call_drops_bindings(node_manager: NodeReplManager) -> None:
    assert node_manager.evaluate("fresh", "var leaked = 41; leaked").value == 41
    assert node_manager.evaluate("fresh", "typeof leaked").value == "number"

    fresh = node_manager.evaluate(
        "fresh", "typeof leaked", fresh_kernel=True,
    )
    assert fresh.ok is True
    assert fresh.value == "undefined"

    # The reset persists: the next ordinary call starts from the fresh kernel.
    assert node_manager.evaluate("fresh", "typeof leaked").value == "undefined"


@requires_node
def test_manager_default_fresh_kernel_mode(tmp_path: Path) -> None:
    manager = NodeReplManager(
        workspace_root=tmp_path, default_timeout=10.0, fresh_kernel=True,
    )
    try:
        assert manager.evaluate("s", "var value = 7; value").value == 7
        assert manager.evaluate("s", "typeof value").value == "undefined"
        # Per-call opt-out keeps state for exactly that call.
        assert manager.evaluate("s", "let kept = 1; kept", fresh_kernel=False).value == 1
        assert manager.evaluate("s", "kept", fresh_kernel=False).value == 1
    finally:
        manager.close_all()


@requires_node
def test_bridge_failure_is_a_rejected_promise(node_manager: NodeReplManager) -> None:
    class BrokenBridge:
        def call(self, method: str, params=None):
            raise BrowserBridgeError("backend exploded", code="browser_action_failed")

    manager = NodeReplManager(
        workspace_root=node_manager._workspace_root or ".",  # noqa: SLF001 - test seam
        browser_bridge=BrokenBridge(),
    )
    try:
        result = manager.evaluate(
            "broken",
            """
            try { await agent.browsers.openTab("https://example.com"); return "no error"; }
            catch (error) { return "code=" + error.code + "; " + error.message; }
            """,
        )
    finally:
        manager.close_all()
    assert result.ok is True, result.error
    assert result.value == "code=browser_action_failed; backend exploded"