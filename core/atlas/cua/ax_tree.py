"""Full Windows accessibility (AX/UIA) tree with bounded traversal.

The Windows driver historically returned only a flat window list; element
actions depended on the external ``cua-driver`` package.  This module adds a
first-party UIA reader that:

* walks a window's full UIA control tree (applications -> windows -> controls);
* returns the stable fields callers need: ``name``, ``role``,
  ``automation_id``, ``bounds``, ``enabled`` and supported ``patterns``;
* enforces hard depth / node / time limits so a pathological tree cannot pin
  the worker;
* gives every node a stable locator, preferring ``automation_id`` then
  ``name+role`` and only falling back to an index path.

Backends are pluggable (``AxTreeProvider``).  The production provider uses
``comtypes`` (or ``pywin32``) UIAutomation; ``pywinauto`` is a secondary
read-only fallback.  If none is importable the module fails closed with
``CUA_AX_UNAVAILABLE`` instead of pretending an empty tree is valid.
"""

from __future__ import annotations

import importlib.util
import os
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .errors import (
    CUA_AX_UNAVAILABLE,
    CUA_ELEMENT_AMBIGUOUS,
    CUA_ELEMENT_NOT_FOUND,
    CuaError,
)

DEFAULT_MAX_DEPTH = 8
DEFAULT_MAX_NODES = 1500
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_CHILDREN_PER_NODE = 400
MAX_DEPTH_CAP = 32
MAX_NODES_CAP = 10_000
MAX_TIMEOUT_SECONDS = 30.0
MAX_NAME_CHARS = 512
MAX_AUTOMATION_ID_CHARS = 256
MAX_PATTERNS = 64

# UIA control type ids (UIAutomationClient.UIA_ControlTypePropertyId values).
_CONTROL_TYPES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}


@dataclass(frozen=True)
class AxLimits:
    """Bounded traversal parameters; every value is clamped to a safe range."""

    max_depth: int = DEFAULT_MAX_DEPTH
    max_nodes: int = DEFAULT_MAX_NODES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_children_per_node: int = DEFAULT_MAX_CHILDREN_PER_NODE

    @classmethod
    def from_values(
        cls,
        *,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        timeout_seconds: float | None = None,
        max_children_per_node: int | None = None,
    ) -> AxLimits:
        return cls(
            max_depth=_clamp_int(max_depth, 1, MAX_DEPTH_CAP, DEFAULT_MAX_DEPTH),
            max_nodes=_clamp_int(max_nodes, 1, MAX_NODES_CAP, DEFAULT_MAX_NODES),
            timeout_seconds=_clamp_float(
                timeout_seconds, 0.05, MAX_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS
            ),
            max_children_per_node=_clamp_int(
                max_children_per_node,
                1,
                MAX_NODES_CAP,
                DEFAULT_MAX_CHILDREN_PER_NODE,
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_depth": self.max_depth,
            "max_nodes": self.max_nodes,
            "timeout_seconds": self.timeout_seconds,
            "max_children_per_node": self.max_children_per_node,
        }


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _clamp_float(value: Any, low: float, high: float, default: float) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


class AxTreeProvider(Protocol):
    """Minimal UIA surface used by the bounded tree builder.

    Implementations return opaque element handles from :meth:`roots` and
    expose a normalized mapping from :meth:`read`.  Tests inject a fake
    provider; production uses :class:`ComUiaProvider` or
    :class:`PywinautoUiaProvider`.
    """

    name: str

    def roots(
        self, *, window_id: int | None = None, pid: int | None = None
    ) -> list[Any]: ...

    def read(self, element: Any) -> Mapping[str, Any]: ...

    def children(self, element: Any) -> list[Any]: ...


# ---------------------------------------------------------------------------
# Provider selection / status
# ---------------------------------------------------------------------------
def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def uia_backend_status() -> dict[str, Any]:
    """Report which UIA backend would be used without touching the desktop."""
    if os.name != "nt":
        return {
            "available": False,
            "backend": None,
            "platform": os.name,
            "reason": "Windows UIA is only available on the win32 platform",
        }
    if _module_available("comtypes"):
        return {"available": True, "backend": "comtypes", "platform": "win32"}
    if _module_available("win32com"):
        return {"available": True, "backend": "pywin32", "platform": "win32"}
    if _module_available("pywinauto"):
        return {"available": True, "backend": "pywinauto", "platform": "win32"}
    return {
        "available": False,
        "backend": None,
        "platform": "win32",
        "reason": (
            "No Windows UIA binding is installed (need comtypes, pywin32 or "
            "pywinauto); the accessibility tree is unavailable"
        ),
    }


def create_windows_uia_provider() -> AxTreeProvider:
    """Construct the best available Windows UIA provider.

    Raises :class:`CuaError` with ``CUA_AX_UNAVAILABLE`` when no binding is
    installed.  Construction does not enumerate windows; that happens on the
    first ``roots`` call.
    """
    if os.name != "nt":
        raise CuaError(
            CUA_AX_UNAVAILABLE,
            "The full accessibility tree requires the active Windows desktop session.",
        )
    if _module_available("comtypes"):
        try:
            return ComUiaProvider()
        except Exception as exc:  # noqa: BLE001 - COM init is environment-specific
            fallback = _build_pywinauto_provider()
            if fallback is not None:
                return fallback
            raise CuaError(
                CUA_AX_UNAVAILABLE,
                f"UIAutomation (comtypes) failed to start and no pywinauto "
                f"fallback is usable: {exc}",
            ) from exc
    if _module_available("win32com"):
        try:
            return PyWin32UiaProvider()
        except Exception as exc:  # noqa: BLE001
            fallback = _build_pywinauto_provider()
            if fallback is not None:
                return fallback
            raise CuaError(
                CUA_AX_UNAVAILABLE,
                f"UIAutomation (pywin32) failed to start: {exc}",
            ) from exc
    provider = _build_pywinauto_provider()
    if provider is not None:
        return provider
    status = uia_backend_status()
    raise CuaError(
        CUA_AX_UNAVAILABLE,
        str(status.get("reason") or "No Windows UIA binding is available."),
        details={"uia": status},
    )


def _build_pywinauto_provider() -> AxTreeProvider | None:
    if not _module_available("pywinauto"):
        return None
    try:
        return PywinautoUiaProvider()
    except Exception:  # noqa: BLE001 - optional fallback must report unavailable
        return None


def _control_type_name(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        text = str(value or "").strip()
        return text or "Unknown"
    return _CONTROL_TYPES.get(number, f"ControlType{number}")


def _rect_payload(left: Any, top: Any, right: Any, bottom: Any) -> dict[str, int]:
    try:
        left_i, top_i, right_i, bottom_i = (
            int(left),
            int(top),
            int(right),
            int(bottom),
        )
    except (TypeError, ValueError, OverflowError):
        return {"x": 0, "y": 0, "width": 0, "height": 0}
    return {
        "x": left_i,
        "y": top_i,
        "width": max(0, right_i - left_i),
        "height": max(0, bottom_i - top_i),
    }


def _patterns_from(value: Any) -> list[str]:
    patterns: list[str] = []
    try:
        iterator = list(value or ())
    except TypeError:
        iterator = []
    for item in iterator:
        name = getattr(item, "ProgrammaticName", None) or getattr(item, "name", None)
        text = str(name or item)
        if text and text not in patterns:
            patterns.append(text)
        if len(patterns) >= MAX_PATTERNS:
            break
    return patterns


@dataclass
class ComUiaProvider:
    """UIAutomation provider shared by comtypes and win32com bindings."""

    name: str = "uia-comtypes"
    automation: Any = None
    _walker: Any = None

    def __post_init__(self) -> None:
        if self.automation is None:
            import comtypes.client

            try:
                from comtypes.gen import UIAutomationClient
            except ImportError:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient
            self.automation = comtypes.client.CreateObject(
                UIAutomationClient.CUIAutomation,
                interface=UIAutomationClient.IUIAutomation,
            )
        self._walker = self.automation.ControlViewWalker

    def roots(
        self, *, window_id: int | None = None, pid: int | None = None
    ) -> list[Any]:
        if window_id is not None:
            element = self.automation.ElementFromHandle(int(window_id))
            return [element] if element is not None else []
        if pid is None:
            return []
        desktop = self.automation.GetRootElement()
        matches: list[Any] = []
        for child in self._children_raw(desktop):
            try:
                if int(child.CurrentProcessId) == int(pid):
                    matches.append(child)
            except Exception:  # noqa: BLE001, S112 - stale elements are skipped
                continue
        return matches

    def read(self, element: Any) -> Mapping[str, Any]:
        rect = element.CurrentBoundingRectangle
        try:
            enabled = bool(element.CurrentIsEnabled)
        except Exception:  # noqa: BLE001 - optional property
            enabled = True
        try:
            offscreen = bool(element.CurrentIsOffscreen)
        except Exception:  # noqa: BLE001 - optional property
            offscreen = False
        try:
            patterns = _patterns_from(element.GetSupportedPatterns())
        except Exception:  # noqa: BLE001 - pattern query is best effort
            patterns = []
        return {
            "name": str(getattr(element, "CurrentName", "") or ""),
            "role": _control_type_name(getattr(element, "CurrentControlType", None)),
            "automation_id": str(getattr(element, "CurrentAutomationId", "") or ""),
            "class_name": str(getattr(element, "CurrentClassName", "") or ""),
            "bounds": _rect_payload(rect.left, rect.top, rect.right, rect.bottom),
            "enabled": enabled,
            "offscreen": offscreen,
            "patterns": patterns,
        }

    def children(self, element: Any) -> list[Any]:
        return self._children_raw(element)

    def _children_raw(self, element: Any) -> list[Any]:
        children: list[Any] = []
        try:
            child = self._walker.GetFirstChildElement(element)
        except Exception:  # noqa: BLE001 - no children / stale element
            return children
        while child is not None:
            children.append(child)
            try:
                child = self._walker.GetNextSiblingElement(child)
            except Exception:  # noqa: BLE001
                break
        return children


class PyWin32UiaProvider(ComUiaProvider):
    """UIAutomation provider backed by ``win32com.client``."""

    name = "uia-pywin32"

    def __init__(self) -> None:
        import win32com.client

        automation = win32com.client.Dispatch(
            "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
        )
        super().__init__(automation=automation)


class PywinautoUiaProvider:
    """Read-only ``pywinauto`` UIA fallback (no pattern list)."""

    name = "uia-pywinauto"

    def __init__(self) -> None:
        from pywinauto import Desktop

        self._desktop = Desktop(backend="uia")

    def roots(
        self, *, window_id: int | None = None, pid: int | None = None
    ) -> list[Any]:
        if window_id is not None:
            try:
                return [self._desktop.window(handle=int(window_id)).wrapper_object()]
            except Exception:  # noqa: BLE001 - window may not exist
                return []
        if pid is None:
            return []
        matches: list[Any] = []
        try:
            windows = self._desktop.windows()
        except Exception:  # noqa: BLE001 - desktop unavailable
            return []
        for window in windows:
            try:
                if int(window.process_id()) == int(pid):
                    matches.append(window.wrapper_object())
            except Exception:  # noqa: BLE001, S112 - stale windows are skipped
                continue
        return matches

    def read(self, element: Any) -> Mapping[str, Any]:
        info = getattr(element, "element_info", None)
        rectangle = getattr(info, "rectangle", None)
        bounds = (
            _rect_payload(
                getattr(rectangle, "left", 0),
                getattr(rectangle, "top", 0),
                getattr(rectangle, "right", 0),
                getattr(rectangle, "bottom", 0),
            )
            if rectangle is not None
            else {"x": 0, "y": 0, "width": 0, "height": 0}
        )
        try:
            enabled = bool(element.is_enabled())
        except Exception:  # noqa: BLE001 - optional
            enabled = True
        try:
            visible = bool(element.is_visible())
        except Exception:  # noqa: BLE001 - optional
            visible = True
        role = str(
            getattr(info, "control_type", None)
            or getattr(info, "control_type_name", None)
            or "Unknown"
        )
        return {
            "name": str(getattr(info, "name", "") or ""),
            "role": _control_type_name(role) if role.isdigit() else role,
            "automation_id": str(getattr(info, "automation_id", "") or ""),
            "class_name": str(getattr(info, "class_name", "") or ""),
            "bounds": bounds,
            "enabled": enabled,
            "offscreen": not visible,
            "patterns": [],
        }

    def children(self, element: Any) -> list[Any]:
        try:
            return list(element.children())
        except Exception:  # noqa: BLE001 - child enumeration failed
            return []


# ---------------------------------------------------------------------------
# Bounded tree builder
# ---------------------------------------------------------------------------
@dataclass
class _Frame:
    ref: Any
    node: dict[str, Any]
    depth: int
    path: list[int]


def build_ax_tree(
    provider: AxTreeProvider,
    *,
    window_id: int | None = None,
    pid: int | None = None,
    limits: AxLimits | Mapping[str, Any] | None = None,
    guard: Callable[[], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Walk the UIA tree under hard limits and return normalized nodes.

    The root is always a normalized node (a synthetic application node when
    ``pid`` resolves to multiple top-level windows).  Individual unreadable
    children are skipped and counted; an unreadable root fails closed.
    """
    if limits is None:
        resolved = AxLimits()
    elif isinstance(limits, AxLimits):
        resolved = limits
    elif isinstance(limits, Mapping):
        resolved = AxLimits.from_values(
            max_depth=limits.get("max_depth"),
            max_nodes=limits.get("max_nodes"),
            timeout_seconds=limits.get("timeout_seconds"),
            max_children_per_node=limits.get("max_children_per_node"),
        )
    else:
        resolved = AxLimits()
    started = clock()
    deadline = started + resolved.timeout_seconds
    tree_id = uuid.uuid4().hex
    truncation: set[str] = set()
    errors = 0
    node_count = 0

    def checkpoint() -> None:
        if guard is not None:
            guard()

    checkpoint()
    try:
        roots = list(provider.roots(window_id=window_id, pid=pid))
    except CuaError:
        raise
    except Exception as exc:  # noqa: BLE001 - COM/pywinauto failure
        raise CuaError(
            CUA_AX_UNAVAILABLE,
            f"Could not resolve an accessibility root: {exc}",
            details={"window_id": window_id, "pid": pid},
        ) from exc
    if not roots:
        raise CuaError(
            CUA_AX_UNAVAILABLE,
            "No accessibility root matched the requested window or process.",
            details={"window_id": window_id, "pid": pid},
        )

    def read_node(ref: Any) -> dict[str, Any] | None:
        try:
            data = provider.read(ref)
        except Exception:  # noqa: BLE001 - skip stale/unreadable controls
            return None
        if not isinstance(data, Mapping):
            return None
        name = str(data.get("name") or "")[:MAX_NAME_CHARS]
        automation_id = str(data.get("automation_id") or "")[:MAX_AUTOMATION_ID_CHARS]
        role = str(data.get("role") or "Unknown")[:128]
        bounds_value = data.get("bounds")
        bounds = bounds_value if isinstance(bounds_value, Mapping) else {}
        return {
            "name": name,
            "role": role,
            "automation_id": automation_id or None,
            # Wire-compatible alias for clients that spell the UIA property
            # the way the platform does.
            "automationId": automation_id or None,
            "class_name": str(data.get("class_name") or "")[:256] or None,
            "bounds": {
                "x": int(bounds.get("x", 0) or 0),
                "y": int(bounds.get("y", 0) or 0),
                "width": max(0, int(bounds.get("width", 0) or 0)),
                "height": max(0, int(bounds.get("height", 0) or 0)),
            },
            "enabled": bool(data.get("enabled", True)),
            "offscreen": bool(data.get("offscreen", False)),
            "patterns": sorted(
                {str(item) for item in data.get("patterns", []) if item}
            )[:MAX_PATTERNS],
            "children": [],
        }

    checkpoint()
    if len(roots) == 1:
        root = read_node(roots[0])
        if root is None:
            raise CuaError(
                CUA_AX_UNAVAILABLE,
                "The accessibility root could not be read.",
                details={"window_id": window_id, "pid": pid},
            )
        root_path: list[int] = []
        frames = [_Frame(roots[0], root, 0, root_path)]
        synthetic_root = None
    else:
        synthetic_root = {
            "name": "",
            "role": "Application",
            "automation_id": None,
            "class_name": None,
            "bounds": {"x": 0, "y": 0, "width": 0, "height": 0},
            "enabled": True,
            "offscreen": False,
            "patterns": [],
            "children": [],
        }
        root = synthetic_root
        frames = []
        for index, ref in enumerate(roots[: resolved.max_children_per_node]):
            if clock() >= deadline:
                truncation.add("timeout")
                break
            if node_count + 1 > resolved.max_nodes:
                truncation.add("max_nodes")
                break
            node = read_node(ref)
            if node is None:
                errors += 1
                continue
            node_path = [index]
            root["children"].append(node)
            node_count += 1
            frames.append(_Frame(ref, node, 1, node_path))
        if len(roots) > resolved.max_children_per_node:
            truncation.add("max_children_per_node")
        if not root["children"]:
            raise CuaError(
                CUA_AX_UNAVAILABLE,
                "No readable accessibility roots were found for the process.",
                details={"pid": pid},
            )
    node_count += 1

    while frames:
        frame = frames.pop()
        checkpoint()
        if clock() >= deadline:
            truncation.add("timeout")
            break
        if node_count >= resolved.max_nodes:
            truncation.add("max_nodes")
            break
        children_refs: list[Any] = []
        if frame.depth >= resolved.max_depth:
            try:
                children_refs = list(provider.children(frame.ref))
            except Exception:  # noqa: BLE001 - depth probe is best effort
                children_refs = []
            if children_refs:
                truncation.add("max_depth")
            continue
        try:
            children_refs = list(provider.children(frame.ref))
        except Exception:  # noqa: BLE001 - unreadable subtree
            errors += 1
            frame.node["children_unreadable"] = True
            continue
        if len(children_refs) > resolved.max_children_per_node:
            truncation.add("max_children_per_node")
            children_refs = children_refs[: resolved.max_children_per_node]
        child_frames: list[_Frame] = []
        for offset, child_ref in enumerate(children_refs):
            if clock() >= deadline:
                truncation.add("timeout")
                break
            if node_count >= resolved.max_nodes:
                truncation.add("max_nodes")
                break
            child_node = read_node(child_ref)
            if child_node is None:
                errors += 1
                continue
            child_path = [*frame.path, offset]
            frame.node["children"].append(child_node)
            node_count += 1
            child_frames.append(
                _Frame(child_ref, child_node, frame.depth + 1, child_path)
            )
        frames.extend(reversed(child_frames))

    nodes: list[tuple[dict[str, Any], list[int]]] = []
    _collect_nodes(root, [], nodes)
    _assign_locators(nodes)
    for node, path in nodes:
        node["node_id"] = _path_text(path)
    elapsed_ms = max(0.0, (clock() - started) * 1000.0)
    return {
        "ok": True,
        "tree_id": tree_id,
        "backend": getattr(provider, "name", None) or type(provider).__name__,
        "platform": os.name,
        "window_id": window_id,
        "pid": pid,
        "root": root,
        "node_count": node_count,
        "truncated": bool(truncation),
        "truncation_reasons": sorted(truncation),
        "unreadable_nodes": errors,
        "limits": resolved.as_dict(),
        "elapsed_ms": round(elapsed_ms, 3),
        "synthetic_root": synthetic_root is not None,
    }


def _collect_nodes(
    node: dict[str, Any], path: list[int], output: list[tuple[dict[str, Any], list[int]]]
) -> None:
    output.append((node, path))
    for index, child in enumerate(node.get("children", [])):
        if isinstance(child, Mapping):
            _collect_nodes(child, [*path, index], output)


def _path_text(path: list[int]) -> str:
    return "0" if not path else ".".join(str(item) for item in path)


def _assign_locators(nodes: list[tuple[dict[str, Any], list[int]]]) -> None:
    automation_ids = Counter(
        node.get("automation_id")
        for node, _path in nodes
        if node.get("automation_id")
    )
    name_roles = Counter(
        (node.get("name"), node.get("role"))
        for node, _path in nodes
        if node.get("name")
    )
    for node, path in nodes:
        automation_id = node.get("automation_id")
        name = node.get("name")
        role = node.get("role")
        if automation_id and automation_ids[automation_id] == 1:
            locator: dict[str, Any] = {
                "strategy": "automation_id",
                "automation_id": automation_id,
                "automationId": automation_id,
            }
        elif name and name_roles[(name, role)] == 1:
            locator = {"strategy": "name_role", "name": name, "role": role}
        else:
            locator = {
                "strategy": "path",
                "path": list(path),
                "roles": [
                    str(ancestor.get("role") or "")
                    for ancestor, ancestor_path in nodes
                    if len(ancestor_path) <= len(path)
                    and path[: len(ancestor_path)] == ancestor_path
                ],
            }
        locator["path"] = list(path)
        locator["node_id"] = _path_text(path)
        node["locator"] = locator


# ---------------------------------------------------------------------------
# Element resolution
# ---------------------------------------------------------------------------
def flatten_ax_tree(tree: Mapping[str, Any] | dict[str, Any]) -> list[dict[str, Any]]:
    """Return every node in depth-first order (root first)."""
    root = tree.get("root") if isinstance(tree, Mapping) else None
    if not isinstance(root, Mapping):
        return []
    output: list[tuple[dict[str, Any], list[int]]] = []
    _collect_nodes(dict(root), [], output)
    return [node for node, _path in output]


def locate_element(
    tree: Mapping[str, Any],
    locator: Mapping[str, Any] | str | None = None,
    *,
    automation_id: str | None = None,
    name: str | None = None,
    role: str | None = None,
    path: Iterable[int] | None = None,
) -> dict[str, Any]:
    """Resolve one node by stable locator or explicit selector fields.

    Raises ``CUA_ELEMENT_NOT_FOUND`` rather than returning ``None`` so callers
    fail closed.  Ambiguous ``name``/``role`` matches raise
    ``CUA_ELEMENT_AMBIGUOUS``.
    """
    root = tree.get("root") if isinstance(tree, Mapping) else None
    if not isinstance(root, Mapping):
        raise CuaError(CUA_ELEMENT_NOT_FOUND, "The accessibility tree has no root.")

    if isinstance(locator, str):
        automation_id = locator
    elif isinstance(locator, Mapping):
        strategy = str(locator.get("strategy") or "")
        if strategy == "automation_id":
            automation_id = str(locator.get("automation_id") or "") or automation_id
        elif strategy == "name_role":
            name = str(locator.get("name") or "") or name
            role = str(locator.get("role") or "") or role
        elif strategy == "path":
            path = locator.get("path") if path is None else path
        else:
            automation_id = str(locator.get("automation_id") or "") or automation_id
            name = str(locator.get("name") or "") or name
            role = str(locator.get("role") or "") or role
            path = locator.get("path") if path is None else path

    if path is not None:
        node: Any = root
        try:
            indices = [int(item) for item in path]
        except (TypeError, ValueError) as exc:
            raise CuaError(
                CUA_ELEMENT_NOT_FOUND, "A locator path must contain integer indices."
            ) from exc
        for index in indices:
            children = node.get("children") if isinstance(node, Mapping) else None
            if not isinstance(children, list) or index < 0 or index >= len(children):
                raise CuaError(
                    CUA_ELEMENT_NOT_FOUND,
                    "No element exists at the requested locator path.",
                    details={"path": indices},
                )
            node = children[index]
        if not isinstance(node, Mapping):
            raise CuaError(CUA_ELEMENT_NOT_FOUND, "The locator path did not resolve.")
        return dict(node)

    matches = find_elements(
        tree, automation_id=automation_id, name=name, role=role, limit=2
    )
    if not matches:
        raise CuaError(
            CUA_ELEMENT_NOT_FOUND,
            "No element matched the requested locator.",
            details={"automation_id": automation_id, "name": name, "role": role},
        )
    if len(matches) > 1:
        raise CuaError(
            CUA_ELEMENT_AMBIGUOUS,
            "The locator matched more than one element; use automationId or a path.",
            details={"name": name, "role": role},
        )
    return matches[0]


def find_elements(
    tree: Mapping[str, Any],
    *,
    automation_id: str | None = None,
    name: str | None = None,
    role: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return nodes matching all supplied selector fields."""
    matches: list[dict[str, Any]] = []
    for node in flatten_ax_tree(tree):
        if automation_id is not None and node.get("automation_id") != automation_id:
            continue
        if name is not None and node.get("name") != name:
            continue
        if role is not None and str(node.get("role") or "").casefold() != str(role).casefold():
            continue
        matches.append(node)
        if len(matches) >= max(1, int(limit)):
            break
    return matches


def ax_tree_capabilities() -> dict[str, Any]:
    """Structured capability advertisement for status/capabilities endpoints."""
    status = uia_backend_status()
    return {
        "supported": bool(status.get("available")),
        "backend": status.get("backend"),
        "platform": os.name,
        "uia_platform": status.get("platform"),
        "reason": status.get("reason"),
        "fields": [
            "name",
            "role",
            "automation_id",
            "bounds",
            "enabled",
            "offscreen",
            "patterns",
        ],
        "locator_strategies": ["automation_id", "name_role", "path"],
        "limits": AxLimits().as_dict(),
        "max_depth_cap": MAX_DEPTH_CAP,
        "max_nodes_cap": MAX_NODES_CAP,
        "max_timeout_seconds": MAX_TIMEOUT_SECONDS,
    }


__all__ = [
    "AxLimits",
    "AxTreeProvider",
    "ComUiaProvider",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "DEFAULT_TIMEOUT_SECONDS",
    "PyWin32UiaProvider",
    "PywinautoUiaProvider",
    "ax_tree_capabilities",
    "build_ax_tree",
    "create_windows_uia_provider",
    "find_elements",
    "flatten_ax_tree",
    "locate_element",
    "uia_backend_status",
]
