# ruff: noqa: E501
"""Workspace-scoped HTML fragment loading and sandbox assembly.

Gen UI documents are authored by the model, so the host treats them as
untrusted: the file must live below the current workspace, must be a real
single-file HTML fragment (no doctype/head/body), and runs inside a sandboxed
iframe with a strict CSP.  The bridge injected here is the only channel back to
the conversation.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from .contract import (
    GEN_UI_HTML_MAX_BYTES,
    GEN_UI_STATIC_DOMAINS,
    GenUiDocument,
    GenUiNotFoundError,
    GenUiPathError,
    GenUiReference,
    GenUiTooLargeError,
    is_absolute_path,
)

_FULL_DOCUMENT_RE = re.compile(r"(?is)<!doctype|<html[\s>]|<head[\s>]|<body[\s>]")
_BASE_TAG_RE = re.compile(r"(?is)<base[\s>]")
_SCRIPT_SRC_RE = re.compile(r"""(?is)<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""")


def _normalized(value: Path) -> str:
    return os.path.normcase(os.path.abspath(str(value)))


def _within(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_normalized(root), _normalized(candidate)]) == _normalized(root)
    except ValueError:  # different drives
        return False


def _allowed_url(url: str, *, schemes: tuple[str, ...]) -> bool:
    lowered = url.strip().lower()
    if lowered.startswith("data:"):
        return True
    if lowered.startswith("#"):
        return True
    for scheme in schemes:
        if lowered.startswith(f"{scheme}:"):
            host_match = re.match(r"^[a-z]+://([^/?#]+)", lowered)
            if host_match is None:
                return False
            host = host_match.group(1).split("@")[-1].split(":")[0]
            return host in GEN_UI_STATIC_DOMAINS
    return False


def assert_html_fragment(fragment: str) -> None:
    """Reject documents that pretend to be a full page or smuggle a base URL."""

    if _FULL_DOCUMENT_RE.search(fragment):
        raise GenUiPathError("可视化文件必须是 HTML 片段，不能包含 doctype/html/head/body")
    if _BASE_TAG_RE.search(fragment):
        raise GenUiPathError("可视化文件不能包含 <base> 标签")
    for url in _SCRIPT_SRC_RE.findall(fragment):
        if not _allowed_url(url, schemes=("https",)):
            raise GenUiPathError(f"可视化文件引用了不允许的脚本来源：{url}")
    for tag in re.findall(r"(?is)<link\b[^>]*>", fragment):
        href_match = re.search(r"""(?is)\bhref\s*=\s*["']([^"']+)["']""", tag)
        rel_match = re.search(r"""(?is)\brel\s*=\s*["']([^"']+)["']""", tag)
        if href_match is None:
            continue
        rel = (rel_match.group(1).lower() if rel_match else "").split()
        if "stylesheet" in rel and not _allowed_url(href_match.group(1), schemes=("https",)):
            raise GenUiPathError(f"可视化文件引用了不允许的样式来源：{href_match.group(1)}")


def resolve_gen_ui_document(workspace_path: str, reference: GenUiReference | str) -> GenUiDocument:
    """Read one fragment from the workspace, refusing escapes and huge files."""

    path_value = reference.path if isinstance(reference, GenUiReference) else reference
    if not isinstance(workspace_path, str) or not workspace_path.strip():
        raise GenUiPathError("缺少工作区路径")
    if not is_absolute_path(workspace_path):
        raise GenUiPathError("工作区路径必须是绝对路径")
    if not is_absolute_path(path_value):
        raise GenUiPathError("可视化路径必须是绝对路径")

    root = Path(workspace_path).expanduser()
    try:
        root_real = root.resolve(strict=True)
    except OSError as exc:
        raise GenUiPathError("工作区不存在") from exc
    if not root_real.is_dir():
        raise GenUiPathError("工作区不是目录")

    target = Path(path_value).expanduser()
    try:
        resolved = target.resolve(strict=True)
    except FileNotFoundError as exc:
        raise GenUiNotFoundError("找不到可视化文件") from exc
    except OSError as exc:
        raise GenUiNotFoundError("找不到可视化文件") from exc

    # Resolve first, then containment: a symlink inside the workspace that
    # points outside would otherwise pass a lexical check.
    if not _within(resolved, root_real):
        raise GenUiPathError("可视化文件不在当前工作区内")
    try:
        info = resolved.lstat()
    except OSError as exc:
        raise GenUiNotFoundError("找不到可视化文件") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise GenUiNotFoundError("找不到可视化文件")
    if info.st_size > GEN_UI_HTML_MAX_BYTES:
        raise GenUiTooLargeError("可视化文件超过 5 MB 限制")

    try:
        fragment = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GenUiPathError("可视化文件必须是 UTF-8 文本") from exc
    assert_html_fragment(fragment)
    return GenUiDocument(path=str(resolved), html=fragment, size=info.st_size)


_THEME_CSS = """
:root {
  color-scheme: light dark;
  --background: #ffffff; --foreground: #1f2430;
  --card: #ffffff; --card-foreground: #1f2430;
  --popover: #ffffff; --popover-foreground: #1f2430;
  --primary: #111827; --primary-foreground: #ffffff;
  --secondary: #f3f4f6; --secondary-foreground: #111827;
  --muted: #f3f4f6; --muted-foreground: #6b7280;
  --accent: #eef2ff; --accent-foreground: #3730a3;
  --destructive: #dc2626; --border: #e5e7eb; --input: #e5e7eb; --ring: #2563eb;
  --blue: #2563eb; --green: #16a34a; --red: #dc2626; --orange: #ea580c;
  --purple: #7c3aed; --yellow: #ca8a04;
  --viz-series-1: #2563eb; --viz-series-2: #16a34a; --viz-series-3: #ea580c;
  --viz-series-4: #7c3aed; --viz-series-5: #0891b2; --viz-series-6: #ca8a04;
  --font-size-base: 14px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --background: #0f1117; --foreground: #e7e9ee;
    --card: #161922; --card-foreground: #e7e9ee;
    --popover: #161922; --popover-foreground: #e7e9ee;
    --primary: #e7e9ee; --primary-foreground: #111827;
    --secondary: #232735; --secondary-foreground: #e7e9ee;
    --muted: #232735; --muted-foreground: #9aa1ad;
    --accent: #26304a; --accent-foreground: #dbe4ff;
    --destructive: #f87171; --border: #2a2f3d; --input: #2a2f3d; --ring: #60a5fa;
    --viz-series-1: #60a5fa; --viz-series-2: #4ade80; --viz-series-3: #fb923c;
    --viz-series-4: #a78bfa; --viz-series-5: #22d3ee; --viz-series-6: #facc15;
  }
}
html, body { margin: 0; padding: 0; background: transparent; color: var(--foreground); font: 400 var(--font-size-base)/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
*, *::before, *::after { box-sizing: border-box; }
"""

_INITIAL_STATE_ID = "atlas-gen-ui-initial-state"

_HOST_BRIDGE = r"""
(function () {
  var state = {};
  try {
    var seed = document.getElementById('atlas-gen-ui-initial-state');
    if (seed && seed.textContent) state = JSON.parse(seed.textContent) || {};
  } catch (error) { state = {}; }
  var tweaks = [];
  function post(type, payload) {
    try { parent.postMessage({ source: 'atlas-genui', type: type, payload: payload || null }, '*'); } catch (error) {}
  }
  function normalizeState(next) {
    var value = next && typeof next === 'object' && !Array.isArray(next) ? next : {};
    return {
      modelContent: Object.prototype.hasOwnProperty.call(value, 'modelContent') ? value.modelContent : null,
      privateContent: Object.prototype.hasOwnProperty.call(value, 'privateContent') ? value.privateContent : null
    };
  }
  function applyTweaks(values) {
    if (!values || typeof values !== 'object') return;
    var root = document.documentElement;
    Object.keys(values).forEach(function (id) {
      if (!/^[a-zA-Z][a-zA-Z0-9_-]{0,63}$/.test(id)) return;
      var value = values[id];
      if (typeof value === 'string' || typeof value === 'number') root.style.setProperty('--gen-ui-' + id, String(value));
    });
  }
  window.zcode = Object.freeze({
    get widgetState() { return state; },
    setWidgetState: function (next) { state = normalizeState(next); post('state', state); return Promise.resolve(); },
    sendFollowUpMessage: function (input) {
      var prompt = typeof input === 'string' ? input : String((input && input.prompt) || '');
      post('followup', { prompt: prompt, title: input && typeof input === 'object' ? input.title : undefined });
      return Promise.resolve();
    },
    openExternal: function (input) {
      var href = typeof input === 'string' ? input : String((input && input.href) || '');
      post('open-external', { href: href });
      return Promise.resolve();
    }
  });
  window.atlasGenUi = Object.freeze({
    registerTweaks: function (groups) { tweaks = Array.isArray(groups) ? groups : []; post('tweaks', { groups: tweaks }); },
    getTweaks: function () { return tweaks; },
    applyTweaks: applyTweaks
  });
  window.addEventListener('message', function (event) {
    if (event.source !== parent || !event.data || event.data.source !== 'atlas-genui-host') return;
    if (event.data.type === 'set-state') { state = normalizeState(event.data.payload); return; }
    if (event.data.type === 'apply-tweaks') { applyTweaks(event.data.payload); return; }
    if (event.data.type === 'capture-image') {
      captureImage().then(function (dataUrl) { post('image', { dataUrl: dataUrl }); })
        .catch(function (error) { post('error', { message: String(error && error.message || error) }); });
    }
  });
  function captureImage() {
    var body = document.body;
    var rect = body.getBoundingClientRect();
    var width = Math.max(1, Math.ceil(rect.width || document.documentElement.clientWidth || 1));
    var height = Math.max(1, Math.ceil(Math.max(body.scrollHeight, rect.height) || 1));
    var clone = body.cloneNode(true);
    clone.querySelectorAll('script').forEach(function (node) { node.remove(); });
    var styles = Array.prototype.map.call(document.querySelectorAll('style'), function (node) { return node.outerHTML; }).join('');
    var markup = new XMLSerializer().serializeToString(clone);
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height + '">' +
      '<foreignObject width="100%" height="100%">' + styles +
      '<div xmlns="http://www.w3.org/1999/xhtml">' + markup + '</div></foreignObject></svg>';
    return new Promise(function (resolve, reject) {
      var image = new Image();
      image.onload = function () {
        try {
          var canvas = document.createElement('canvas');
          canvas.width = width; canvas.height = height;
          var context = canvas.getContext('2d');
          context.drawImage(image, 0, 0);
          resolve(canvas.toDataURL('image/png'));
        } catch (error) { reject(error); }
      };
      image.onerror = function () { reject(new Error('可视化图片渲染失败')); };
      image.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
    });
  }
  function reportHeight() {
    var height = Math.max(
      document.body ? document.body.scrollHeight : 0,
      document.documentElement ? document.documentElement.scrollHeight : 0
    );
    post('height', { height: Math.ceil(height) });
  }
  var frame = 0;
  function scheduleHeight() {
    if (frame) return;
    frame = requestAnimationFrame(function () { frame = 0; reportHeight(); });
  }
  if (typeof ResizeObserver !== 'undefined') {
    var observer = new ResizeObserver(scheduleHeight);
    observer.observe(document.documentElement);
    if (document.body) observer.observe(document.body);
  }
  if (typeof MutationObserver !== 'undefined') {
    new MutationObserver(scheduleHeight).observe(document.documentElement, { childList: true, subtree: true, attributes: true });
  }
  window.addEventListener('load', scheduleHeight);
  window.addEventListener('resize', scheduleHeight);
  scheduleHeight();
  post('ready', {});
})();
"""


def _json_for_script(value: Any) -> str:
    """JSON safe inside a <script type=application/json> element."""

    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def build_sandbox_document(
    fragment: str,
    *,
    title: str = "",
    state: dict[str, Any] | None = None,
    dark: bool = False,
) -> str:
    """Assemble a full sandbox document around one trusted-fragment string.

    Known CDN script URLs are swapped for the pinned local copies first; a
    fragment that uses D3/Lucide/Floating UI therefore renders offline.
    """

    assert isinstance(fragment, str) and fragment
    try:
        from .assets import _calendar_script, localize_vendor_scripts

        fragment, _localized = localize_vendor_scripts(fragment)
        fragment = _calendar_script(fragment) + fragment
    except Exception:  # noqa: BLE001 - assets are an optional enhancement
        pass
    payload = state if isinstance(state, dict) else {}
    csp = (
        "default-src 'none'; "
        # ``data:`` admits the bundled offline vendor fallback (D3/Lucide/
        # Floating UI) when a fragment named the matching CDN URL.
        "script-src 'unsafe-inline' data: " + " ".join(f"https://{host}" for host in GEN_UI_STATIC_DOMAINS) + "; "
        "style-src 'unsafe-inline' " + " ".join(f"https://{host}" for host in GEN_UI_STATIC_DOMAINS) + "; "
        "img-src data: " + " ".join(f"https://{host}" for host in GEN_UI_STATIC_DOMAINS) + "; "
        "font-src data: " + " ".join(f"https://{host}" for host in GEN_UI_STATIC_DOMAINS) + "; "
        "media-src data: https:; connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'"
    )
    safe_title = html_lib.escape(title or "Gen UI", quote=True)
    scheme = "dark" if dark else "light"
    return (
        "<!doctype html><html lang=\"zh-CN\" data-theme=\"" + scheme + "\"><head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{html_lib.escape(csp, quote=True)}\">"
        f"<title>{safe_title}</title>"
        f"<style>{_THEME_CSS}</style>"
        "<style>html,body{overflow-x:hidden}html::-webkit-scrollbar,body::-webkit-scrollbar{display:none;width:0}</style>"
        f"<script type=\"application/json\" id=\"{_INITIAL_STATE_ID}\">{_json_for_script(payload)}</script>"
        "</head><body>"
        f"{fragment}"
        f"<script>{_HOST_BRIDGE}</script>"
        "</body></html>"
    )


_EXPORT_STUB = """
<script>
window.zcode = window.zcode || {
  widgetState: null,
  setWidgetState: function () { return Promise.resolve(); },
  sendFollowUpMessage: function () { return Promise.resolve(); },
  openExternal: function (input) { if (input && input.href) window.open(input.href, '_blank', 'noopener'); return Promise.resolve(); }
};
</script>
"""


def build_export_document(fragment: str, title: str = "") -> str:
    """Wrap a fragment as a standalone, offline-friendly HTML document.

    When the visualize skill assets are bundled the document is the real
    two-layer standalone shell (inner kit inside a sandboxed iframe), with the
    vendor scripts embedded as data URLs.  The small wrapper below stays as a
    lossless fallback for installs without the optional asset pack.
    """

    try:
        from .assets import build_standalone_export

        return build_standalone_export(fragment, title)
    except Exception:  # noqa: BLE001 - fall back to the minimal wrapper
        pass
    safe_title = html_lib.escape(title or "Visualization", quote=True)
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{safe_title}</title><style>{_THEME_CSS}</style>"
        "<style>html,body{margin:0;padding:0;background:var(--background);color:var(--foreground)}</style>"
        f"{_EXPORT_STUB}</head><body>{fragment}</body></html>"
    )


def export_filename(title: str, path: str) -> str:
    """A safe, deterministic download name derived from the reference."""

    raw = (title or "").strip() or Path(path).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")
    return f"{slug or 'visualization'}.html"
