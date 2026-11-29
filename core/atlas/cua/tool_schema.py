"""OpenAI-style tool schemas for the Atlas Computer Use surface.

Kept identical to the historical ``atlas.tools.computer_use.COMPUTER_TOOLS``
surface (the model must not see a second desktop tool set).  The legacy module
re-exports these objects.
"""

from __future__ import annotations

from typing import Any


def _tool(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    if name in {
        "computer_observe", "computer_window", "computer_mouse",
        "computer_keyboard", "computer_clipboard",
    }:
        properties = {**properties, "grant_id": {"type": "string", "minLength": 1}}
        description += (
            " Every action requires the grant_id returned by an approved "
            "computer_request_access in this run."
        )
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


COMPUTER_TOOLS = [
    _tool(
        "computer_request_access",
        "Request user approval for Computer Use in this run. Waits until the user "
        "approves or denies; approval is bound to this run, revoked by stop, and "
        "expires after 30 minutes.",
        {
            "reason": {"type": "string", "minLength": 1},
            "scope": {"type": "string", "enum": ["desktop", "window"]},
            "window_id": {"type": "integer", "minimum": 1},
        },
        ["reason", "scope"],
    ),
    _tool(
        "computer_stop",
        "Immediately stop Computer Use for this run, including pending approval and "
        "in-flight CUA I/O where the host driver supports cancellation. This stop "
        "is latched for the rest of the run.",
        {},
        [],
    ),
    _tool(
        "computer_observe",
        (
            "Capture the real Windows desktop or a monitor/window and return the image to your "
            "next visual reasoning step. Coordinates use virtual desktop pixels, including "
            "negative monitor origins. Set include_ax_tree=true to also return the bounded "
            "UIA control tree with stable element locators."
        ),
        {
            "target": {"type": "string", "enum": ["desktop", "monitor", "active_window", "window"]},
            "monitor_id": {"type": "integer", "minimum": 1},
            "window_id": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "snapshot_id": {"type": "string"},
            "element_index": {"type": "integer", "minimum": 0},
            "element_token": {"type": "string"},
            "include_ax_tree": {"type": "boolean"},
            "ax_max_depth": {"type": "integer", "minimum": 1, "maximum": 32},
            "ax_max_nodes": {"type": "integer", "minimum": 1, "maximum": 10000},
            "ax_timeout_seconds": {"type": "number", "minimum": 0.05, "maximum": 30},
        },
        [],
    ),
    _tool(
        "computer_window",
        (
            "List and manage ordinary visible Windows application windows. Window ids are HWND "
            "values returned by list/observe. action='ax_tree' returns the bounded UIA tree; "
            "action='locate_element' resolves a stable locator; action='open_app' launches an "
            "allowlisted executable without a shell."
        ),
        {
            "action": {
                "type": "string",
                "enum": [
                    "list",
                    "focus",
                    "restore",
                    "minimize",
                    "maximize",
                    "move",
                    "resize",
                    "close",
                    "ax_tree",
                    "locate_element",
                    "open_app",
                    "list_apps",
                    "observe_app",
                ],
            },
            "window_id": {"type": "integer", "minimum": 1},
            "app_id": {"type": "string", "maxLength": 200},
            "include_ax_tree": {"type": "boolean"},
            "include_screenshot": {"type": "boolean"},
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "width": {"type": "integer", "minimum": 1},
            "height": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "include_children": {"type": "boolean"},
            "max_depth": {"type": "integer", "minimum": 1, "maximum": 32},
            "max_nodes": {"type": "integer", "minimum": 1, "maximum": 10000},
            "timeout_seconds": {"type": "number", "minimum": 0.05, "maximum": 30},
            "locator": {"type": "object"},
            "automation_id": {"type": "string"},
            "name": {"type": "string"},
            "role": {"type": "string"},
            "element_path": {"type": "array", "items": {"type": "integer", "minimum": 0}},
            "application": {"type": "string"},
            "executable": {"type": "string"},
            "application_args": {
                "type": "array",
                "items": {"type": "string", "maxLength": 1024},
                "maxItems": 16,
            },
            "activate": {"type": "boolean"},
            "new_instance": {"type": "boolean"},
            "urls": {
                "type": "array",
                "items": {"type": "string", "maxLength": 2048},
                "maxItems": 8,
            },
        },
        ["action"],
    ),
    _tool(
        "computer_mouse",
        "Control the real Windows mouse in virtual desktop screenshot coordinates. Include the "
        "latest frame_id to reject stale coordinates.",
        {
            "action": {
                "type": "string",
                "enum": [
                    "move",
                    "move_relative",
                    "click",
                    "double_click",
                    "mouse_down",
                    "mouse_up",
                    "drag",
                    "scroll",
                ],
            },
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "dx": {"type": "integer"},
            "dy": {"type": "integer"},
            "button": {"type": "string", "enum": ["left", "right", "middle"]},
            "amount": {"type": "integer"},
            "horizontal": {"type": "boolean"},
            "from_x": {"type": "integer"},
            "from_y": {"type": "integer"},
            "window_id": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "frame_id": {"type": "integer", "minimum": 1},
            "snapshot_id": {"type": "string"},
            "element_index": {"type": "integer", "minimum": 0},
            "element_token": {"type": "string"},
            "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
            "strategy": {"type": "string", "enum": ["auto", "a11y", "event"]},
        },
        ["action"],
    ),
    _tool(
        "computer_keyboard",
        (
            "Type Unicode text or send Windows keys/hotkeys. Unicode text uses native SendInput "
            "and supports Chinese. strategy='a11y' uses the addressed element only; "
            "strategy='event' always sends real input; hold_seconds holds a pressed key."
        ),
        {
            "action": {"type": "string", "enum": ["type", "press", "down", "up", "hotkey"]},
            "text": {"type": "string"},
            "method": {"type": "string", "enum": ["keys", "paste"]},
            "key": {"type": "string"},
            "keys": {"type": "array", "items": {"type": "string"}},
            "hold_seconds": {"type": "number", "minimum": 0, "maximum": 10},
            "window_id": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "snapshot_id": {"type": "string"},
            "element_index": {"type": "integer", "minimum": 0},
            "element_token": {"type": "string"},
            "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
            "strategy": {"type": "string", "enum": ["auto", "a11y", "event"]},
        },
        ["action"],
    ),
    _tool(
        "computer_clipboard",
        "Read or write the current Windows user's text clipboard.",
        {"action": {"type": "string", "enum": ["read", "write"]}, "text": {"type": "string"}},
        ["action"],
    ),
]


__all__ = ["COMPUTER_TOOLS", "_tool"]
