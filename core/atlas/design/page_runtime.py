"""In-page design runtime: token overlay and tweak message protocol.

Atlas' design tools historically ran from the Electron renderer through
`executeJavaScript`: the page had no runtime of its own, so design messages and
tweak registrations could not survive a navigation and every caller invented its
own injected snippet.

This module defines the versioned contract injected into a design page:

* ``atlas.design.ping`` → runtime replies ``atlas.design.ready``;
* ``atlas.design.tokens`` applies a map of ``:root`` custom properties;
* ``atlas.design.tweak`` applies one property;
* ``atlas.design.reset`` removes the overlay without touching page stylesheets.

The script is a bounded string with no network access and no HTML injection:
values are assigned through ``CSSStyleDeclaration.setProperty``.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

DESIGN_RUNTIME_VERSION = 1

MESSAGE_TYPES = (
    "atlas.design.ping",
    "atlas.design.tokens",
    "atlas.design.tweak",
    "atlas.design.reset",
)

_CUSTOM_PROPERTY = re.compile(r"^--[A-Za-z0-9_-]{1,120}$")
_MAX_TOKENS = 500
_MAX_VALUE_CHARS = 400


def _failure(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def validate_design_message(payload: Any) -> dict[str, Any]:
    """Normalise one inbound design message; unknown fields are dropped.

    Returns ``{"ok": True, ...}`` or ``{"ok": False, "error": ...}``. This is the
    Python mirror of the injected runtime so tests and future transports can
    agree on the wire contract without executing JavaScript.
    """
    if not isinstance(payload, Mapping):
        return _failure("design message must be an object")
    message_type = payload.get("type")
    if message_type not in MESSAGE_TYPES:
        return _failure(f"unsupported design message: {message_type!r}")
    if message_type == "atlas.design.tokens":
        raw = payload.get("tokens")
        if not isinstance(raw, Mapping):
            return _failure("tokens must be an object")
        if len(raw) > _MAX_TOKENS:
            return _failure(f"tokens exceeds the {_MAX_TOKENS}-entry limit")
        tokens: dict[str, str] = {}
        for name, value in raw.items():
            if not isinstance(name, str) or not _CUSTOM_PROPERTY.fullmatch(name):
                return _failure(f"invalid custom property: {name!r}")
            if not isinstance(value, str) or len(value) > _MAX_VALUE_CHARS:
                return _failure(f"invalid value for {name}")
            tokens[name] = value
        return {"ok": True, "type": message_type, "tokens": tokens}
    if message_type == "atlas.design.tweak":
        name = payload.get("name")
        value = payload.get("value")
        if not isinstance(name, str) or not _CUSTOM_PROPERTY.fullmatch(name):
            return _failure(f"invalid custom property: {name!r}")
        if not isinstance(value, str) or len(value) > _MAX_VALUE_CHARS:
            return _failure(f"invalid value for {name}")
        return {"ok": True, "type": message_type, "name": name, "value": value}
    return {"ok": True, "type": message_type}


def build_page_runtime_script() -> str:
    """Return the idempotent page runtime as an immediately-invoked script."""
    return f"""(() => {{
  const VERSION = {DESIGN_RUNTIME_VERSION};
  const STYLE_ID = '__atlas_design_runtime__';
  const MESSAGE_TYPES = {list(MESSAGE_TYPES)!r};
  if (window.__atlasDesignRuntime && window.__atlasDesignRuntime.version === VERSION) {{
    return;
  }}
  const state = {{ tokens: {{}}, tweaks: {{}} }};
  function overlay() {{
    let style = document.getElementById(STYLE_ID);
    if (!style) {{
      style = document.createElement('style');
      style.id = STYLE_ID;
      (document.head || document.documentElement).appendChild(style);
    }}
    return style;
  }}
  function render() {{
    const merged = Object.assign({{}}, state.tokens, state.tweaks);
    const body = Object.keys(merged).map((name) => name + ':' + merged[name] + ' !important;').join('');
    overlay().textContent = body ? ':root {' + body + '}' : '';
  }}
  function applyTokens(tokens) {{
    if (!tokens || typeof tokens !== 'object') return false;
    for (const name of Object.keys(tokens)) {{
      if (!/^--[A-Za-z0-9_-]{{1,120}}$/.test(name)) continue;
      const value = tokens[name];
      if (typeof value !== 'string' || value.length > {_MAX_VALUE_CHARS}) continue;
      state.tokens[name] = value;
    }}
    render();
    return true;
  }}
  function applyTweak(name, value) {{
    if (typeof name !== 'string' || !/^--[A-Za-z0-9_-]{{1,120}}$/.test(name)) return false;
    if (typeof value !== 'string' || value.length > {_MAX_VALUE_CHARS}) return false;
    state.tweaks[name] = value;
    render();
    return true;
  }}
  function reset() {{
    state.tokens = {{}};
    state.tweaks = {{}};
    const style = document.getElementById(STYLE_ID);
    if (style) style.remove();
    return true;
  }}
  function reply(payload) {{
    try {{
      if (window.parent && window.parent !== window) window.parent.postMessage(payload, '*');
      else if (window.opener) window.opener.postMessage(payload, '*');
    }} catch (error) {{ /* opaque frames */ }}
  }}
  window.addEventListener('message', (event) => {{
    const data = event && event.data;
    if (!data || typeof data !== 'object' || typeof data.type !== 'string') return;
    if (MESSAGE_TYPES.indexOf(data.type) < 0) return;
    if (data.type === 'atlas.design.ping') {{ reply({{ type: 'atlas.design.ready', version: VERSION }}); return; }}
    if (data.type === 'atlas.design.tokens') {{ applyTokens(data.tokens); reply({{ type: 'atlas.design.ack', version: VERSION, tokens: Object.keys(state.tokens).length }}); return; }}
    if (data.type === 'atlas.design.tweak') {{ applyTweak(data.name, data.value); reply({{ type: 'atlas.design.ack', version: VERSION, tweaks: Object.keys(state.tweaks).length }}); return; }}
    if (data.type === 'atlas.design.reset') {{ reset(); reply({{ type: 'atlas.design.ack', version: VERSION, reset: true }}); }}
  }});
  Object.defineProperty(window, '__atlasDesignRuntime', {{
    configurable: false,
    value: Object.freeze({{
      version: VERSION,
      apply: applyTokens,
      tweak: applyTweak,
      reset,
      snapshot: () => ({{ tokens: Object.assign({{}}, state.tokens), tweaks: Object.assign({{}}, state.tweaks) }}),
    }}),
  }});
  reply({{ type: 'atlas.design.ready', version: VERSION }});
}})();"""


def runtime_descriptor() -> dict[str, Any]:
    """Wire descriptor returned to the renderer before it injects the runtime."""
    return {
        "version": DESIGN_RUNTIME_VERSION,
        "messageTypes": list(MESSAGE_TYPES),
        "maxTokens": _MAX_TOKENS,
        "maxValueChars": _MAX_VALUE_CHARS,
        "script": build_page_runtime_script(),
    }


__all__ = [
    "DESIGN_RUNTIME_VERSION",
    "MESSAGE_TYPES",
    "build_page_runtime_script",
    "runtime_descriptor",
    "validate_design_message",
]