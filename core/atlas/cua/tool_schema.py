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
            "negative monitor origins."
        ),
        {
            "target": {"type": "string", "enum": ["desktop", "monitor", "active_window", "window"]},
            "monitor_id": {"type": "integer", "minimum": 1},
            "window_id": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "snapshot_id": {"type": "string"},
            "element_index": {"type": "integer", "minimum": 0},
            "element_token": {"type": "string"},
        },
        [],
    ),
    _tool(
        "computer_window",
        (
            "List and manage ordinary visible Windows application windows. Window ids are HWND "
            "values returned by list/observe."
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
                ],
            },
            "window_id": {"type": "integer", "minimum": 1},
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "width": {"type": "integer", "minimum": 1},
            "height": {"type": "integer", "minimum": 1},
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
        },
        ["action"],
    ),
    _tool(
        "computer_keyboard",
        (
            "Type Unicode text or send Windows keys/hotkeys. Unicode text uses native SendInput "
            "and supports Chinese."
        ),
        {
            "action": {"type": "string", "enum": ["type", "press", "down", "up", "hotkey"]},
            "text": {"type": "string"},
            "method": {"type": "string", "enum": ["keys", "paste"]},
            "key": {"type": "string"},
            "keys": {"type": "array", "items": {"type": "string"}},
            "window_id": {"type": "integer", "minimum": 1},
            "pid": {"type": "integer", "minimum": 1},
            "snapshot_id": {"type": "string"},
            "element_index": {"type": "integer", "minimum": 0},
            "element_token": {"type": "string"},
            "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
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
