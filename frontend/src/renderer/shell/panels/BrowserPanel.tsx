import { localizeTable, t } from '../../services/i18n';
import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { ArrowLeft, ArrowRight, BoxSelect, Code2, Crosshair, FileText, Plus, ScrollText, ExternalLink, Globe, Monitor, RotateCw, Smartphone, Tablet, X, Paintbrush } from 'lucide-react';
import type { AgentEvent } from '../../../types/runtime';
import { backend } from '../../store/useAtlasStore';
import BrowserRecorderPanel, { type BrowserStepView } from '../../components/x2/BrowserRecorderPanel';
import DesignOverlayToolbar from '../../components/browser-design/DesignOverlayToolbar';
import { applyDesignPatch, classifyDesignToken, createDesignPatch, serializeDesignPatches, type DesignToken, type DesignTokenPatch } from '../../components/browser-design/designInspector';
import { createInspectRequestBody, ELEMENT_INSPECTOR_CLEANUP, ELEMENT_INSPECTOR_SCRIPT, normalizeInspectedElement, toDesignInspection, type DesignSuggestion, type ElementInspection, type SourceCandidate } from '../../components/browser-design/elementInspector';
import { createSignalsRequestBody, createSignalSessionId, normalizeSignalBatch, PAGE_SIGNALS_DRAIN, PAGE_SIGNALS_SCRIPT, PAGE_SIGNALS_STOP, toPageSignalSummary, type PageSignalEvent, type PageSignalSummary } from '../../components/browser-design/pageSignals';
import { buildDesignEdits, createApplyRequestBody, createConfirmRequestBody, createDesignEdit, createRollbackRequestBody, toDesignApplyPlan, toDesignRollbackResult, toDesignTransaction, type DesignApplyPlan, type DesignEdit } from '../../components/browser-design/sourceEdit';
import { api } from '../../services/api';
import { cn } from '../../ui/cn';
import { ESCAPE_PRIORITY, registerEscapeHandler } from '../../ui/escapeLayers';
import { isImeComposing, isSubmitEnter } from '../../ui/inputModality';
import { Empty } from './Empty';
import { BROWSER_FAILURE_GUIDE, classifyBrowserFailure, type BrowserFailureKind } from './browserErrors';
import { BROWSER_HOST_MAX_TABS, type BrowserHostApi, type BrowserHostBounds, type BrowserHostEvent, type BrowserHostState, type BrowserHostTab } from '../../../shared/ipc';

declare global {
  interface Window {
    atlasBrowserDesktop?: {
      getSitePermissions(origin: string): Promise<{ origin: string | null; permissions: Record<string, boolean> }>;
      setSitePermission(origin: string, permission: string, enabled: boolean): Promise<{ ok: boolean; permissions?: Record<string, boolean> }>;
    };
  }
}

/** Must match BROWSER_PARTITION in the Electron main process: pages here never share the app's session. */
const PARTITION = 'persist:atlas-browser';
/** Keep a bounded working set of live Chromium guests and restore older tabs from their last URL. */
const MAX_LIVE_WEBVIEWS = 6;
const SITE_PERMISSION_QUERY = `(() => {
  const names = ['microphone', 'camera', 'notifications', 'geolocation', 'clipboard-read', 'clipboard-write'];
  return Promise.all(names.map(async (name) => {
    try { const result = await navigator.permissions.query({ name }); return [name, result.state]; }
    catch { return [name, 'unsupported']; }
  })).then((rows) => ({ origin: location.origin, permissions: Object.fromEntries(rows) }));
})()`;
const USER_RECORDER_INSTALL = `(() => {
  if (window.__atlasUserRecorder) return true;
  const key = '__atlas_browser_steps';
  const selector = (el) => {
    const parts = [];
    for (; el && el.nodeType === 1 && parts.length < 6; el = el.parentElement) {
      if (el.id) { parts.unshift('#' + CSS.escape(el.id)); break; }
      let part = el.tagName.toLowerCase();
      const label = el.getAttribute('aria-label') || el.getAttribute('name');
      if (label) part += '[aria-label="' + CSS.escape(label.slice(0, 80)) + '"]';
      else { const siblings = el.parentElement ? [...el.parentElement.children].filter((node) => node.tagName === el.tagName) : []; if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')'; }
      parts.unshift(part);
    }
    return parts.join(' > ');
  };
  const target = (el) => String(el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.textContent || el.tagName).trim().replace(/\\s+/g, ' ').slice(0, 220);
  const push = (item) => { try { const old = JSON.parse(localStorage.getItem(key) || '[]'); old.push({ ...item, url: location.href }); localStorage.setItem(key, JSON.stringify(old.slice(-40))); } catch {} };
  const click = (event) => { const el = event.target?.closest?.('button,a,[role=button],input[type=button],input[type=submit]'); if (el) push({ action: 'click', selector: selector(el), target: target(el) }); };
  const input = (event) => { const el = event.target; if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement)) return;
    const password = el instanceof HTMLInputElement && el.type.toLowerCase() === 'password';
    push({ action: 'type', selector: selector(el), target: target(el), password_field: password, value: password ? undefined : el.value }); };
  document.addEventListener('click', click, true); document.addEventListener('change', input, true);
  window.__atlasUserRecorder = { click, input }; return true;
})()`;
const USER_RECORDER_READ = `(() => { try { const key = '__atlas_browser_steps'; const rows = JSON.parse(localStorage.getItem(key) || '[]'); localStorage.removeItem(key); return Array.isArray(rows) ? rows : []; } catch { return []; } })()`;
const USER_RECORDER_REMOVE = `(() => { const rec = window.__atlasUserRecorder; if (!rec) return; document.removeEventListener('click', rec.click, true); document.removeEventListener('change', rec.input, true); delete window.__atlasUserRecorder; localStorage.removeItem('__atlas_browser_steps'); })()`;

/** Viewport presets for checking a page at other sizes; the panel scales them down to fit. */
const DEVICES = localizeTable({
  fit: { label: t("自适应"), width: 0, height: 0, icon: Globe },
  phone: { label: t("手机"), width: 390, height: 844, icon: Smartphone },
  tablet: { label: t("平板"), width: 820, height: 1180, icon: Tablet },
  desktop: { label: t("桌面"), width: 1440, height: 900, icon: Monitor },
} as const);
type Device = keyof typeof DEVICES;

/** What the user picked on a page, ready to hand to the Agent. */
export interface PickedElement {
  /** A single element, or a dragged rectangle and the text inside it. */
  kind: 'element' | 'region';
  url: string;
  selector: string;
  tag: string;
  text: string;
  html: string;
  pageTitle?: string;
  xpath?: string;
  role?: string;
  accessibleName?: string;
  attributes?: Record<string, string>;
  computedStyle?: Record<string, string>;
  contextText?: string;
  viewportRect?: Rect;
  screenshot?: string;
}

/**
 * The operations the panel needs from a page surface. `<webview>` supplies them
 * directly; the main-process host supplies an IPC-backed proxy with the same shape,
 * so tab state, agent commands and design tools never fork by mode.
 */
interface BrowserViewSurface {
  src: string;
  canGoBack(): boolean;
  canGoForward(): boolean;
  goBack(): void;
  goForward(): void;
  reload(): void;
  stop(): void;
  getURL(): string;
  loadURL(url: string): Promise<void>;
  openDevTools(): void;
  getZoomFactor(): number;
  getWebContentsId(): number;
  setZoomFactor(factor: number): void;
  executeJavaScript<T>(code: string): Promise<T>;
  capturePage(): Promise<{ toDataURL(): string }>;
  findInPage(text: string, options?: { forward?: boolean; findNext?: boolean; matchCase?: boolean }): number;
  stopFindInPage(action: 'clearSelection' | 'keepSelection' | 'activateSelection'): void;
}

interface WebviewElement extends BrowserViewSurface, HTMLElement {}

/** IPC-backed surface for a tab whose page lives in a main-process WebContentsView. */
class HostViewProxy implements BrowserViewSurface {
  src = '';
  private zoomFactor = 1;

  constructor(
    private readonly bridge: BrowserHostApi,
    private readonly hostId: string,
    private readonly read: () => BrowserHostTab | undefined,
  ) {}

  canGoBack(): boolean { return this.read()?.canGoBack ?? false; }
  canGoForward(): boolean { return this.read()?.canGoForward ?? false; }
  goBack(): void { void this.bridge.back(this.hostId).catch(() => undefined); }
  goForward(): void { void this.bridge.forward(this.hostId).catch(() => undefined); }
  reload(): void { void this.bridge.reload(this.hostId).catch(() => undefined); }
  stop(): void { void this.bridge.stop(this.hostId).catch(() => undefined); }
  getURL(): string { return this.read()?.url ?? ''; }
  async loadURL(url: string): Promise<void> {
    const result = await this.bridge.navigate(this.hostId, url);
    if (!result.ok) throw new Error(result.message);
    await this.waitForNavigation();
  }
  /** Match <webview>.loadURL semantics: resolve once the new document stops loading. */
  private waitForNavigation(): Promise<void> {
    return new Promise((resolve) => {
      const deadline = Date.now() + 15_000;
      const check = () => {
        const tab = this.read();
        if (!tab || !tab.loading || Date.now() >= deadline) { resolve(); return; }
        window.setTimeout(check, 50);
      };
      check();
    });
  }
  openDevTools(): void { void this.bridge.openDevTools(this.hostId).catch(() => undefined); }
  getZoomFactor(): number { return this.zoomFactor; }
  getWebContentsId(): number { return this.read()?.webContentsId ?? 0; }
  setZoomFactor(factor: number): void {
    this.zoomFactor = factor;
    void this.bridge.setZoom(this.hostId, factor).catch(() => undefined);
  }
  async executeJavaScript<T>(code: string): Promise<T> {
    const result = await this.bridge.execute(this.hostId, code);
    if (!result.ok) throw new Error(result.message);
    return result.value as T;
  }
  async capturePage(): Promise<{ toDataURL(): string }> {
    const result = await this.bridge.capture(this.hostId);
    const dataUrl = result.ok ? result.dataUrl : '';
    return { toDataURL: () => dataUrl };
  }
  findInPage(text: string, options?: { forward?: boolean; findNext?: boolean; matchCase?: boolean }): number {
    void this.bridge.find(this.hostId, text, options).catch(() => undefined);
    return 0;
  }
  stopFindInPage(action: 'clearSelection' | 'keepSelection' | 'activateSelection'): void {
    void this.bridge.stopFind(this.hostId, action).catch(() => undefined);
  }
}

interface BrowserTab {
  id: number;
  /** Set once when the tab first loads; changing it later would reload the embedded page. */
  initialUrl: string;
  /** Current committed page URL, independent from the webview's immutable initial `src`. */
  url: string;
  /** Address-bar text is stored per tab so an unfinished edit survives tab switches. */
  address: string;
  title: string;
  zoom: number;
  /** Used for LRU guest residency; a suspended guest is re-created at its current URL on demand. */
  lastActivatedAt: number;
}

function tabTitle(url: string): string {
  if (!url) return t("新标签页");
  try { return new URL(url).host || url; } catch { return url; }
}

function sameWorkspace(left: string, right: string): boolean {
  const normalizeWorkspace = (value: string) => {
    const normalized = value.trim().replace(/\\/g, '/').replace(/\/+$/, '');
    return /^[a-z]:\//i.test(normalized) ? normalized.toLowerCase() : normalized;
  };
  return normalizeWorkspace(left) === normalizeWorkspace(right);
}

type UserTabCommand = { command_id: string; tab_id: string; action: string; payload: Record<string, unknown> };
async function executeUserTabCommand(view: BrowserViewSurface, command: UserTabCommand, refMaps: Map<string, string[]>): Promise<Record<string, unknown>> {
  const payload = command.payload;
  switch (command.action) {
    case 'navigate': {
      const target = typeof payload.url === 'string' ? payload.url : '';
      let parsed: URL;
      try { parsed = new URL(target); } catch { throw new Error('Invalid browser URL'); }
      if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.username || parsed.password) throw new Error('Only credential-free HTTP(S) navigation is allowed');
      await view.loadURL(target);
      refMaps.delete(command.tab_id);
      const page = await view.executeJavaScript<{ title: string }>('({ title: document.title })');
      return { success: true, url: view.getURL(), title: page.title };
    }
    case 'snapshot': {
      const bodyLimit = payload.full === true ? 40000 : 12000;
      const snapshot = await view.executeJavaScript<{ snapshot: string; refs: string[]; element_count: number }>(`(() => {
        const nodes = [...document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="link"]')]
          .filter((el) => el.getClientRects().length && !el.disabled).slice(0, 120);
        const selectorFor = (el) => {
          if (el.id) return '#' + CSS.escape(el.id);
          const parts = [];
          for (let node = el; node && node.nodeType === 1 && parts.length < 8; node = node.parentElement) {
            let part = node.tagName.toLowerCase();
            const siblings = node.parentElement ? [...node.parentElement.children].filter((sibling) => sibling.tagName === node.tagName) : [];
            if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')';
            parts.unshift(part);
            if (node.id) { parts[0] = '#' + CSS.escape(node.id); break; }
          }
          return parts.join(' > ');
        };
        const refs = nodes.map(selectorFor);
        const rows = nodes.map((el, i) => {
          const label = (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.value || el.placeholder || el.textContent || el.tagName)
            .replace(/\\s+/g, ' ').trim().slice(0, 180);
          return '[@e' + (i + 1) + '] ' + el.tagName.toLowerCase() + (label ? ' ' + label : '');
        });
        const body = (document.body?.innerText || '').replace(/\\n{3,}/g, '\\n\\n').slice(0, ${bodyLimit});
        return { snapshot: (document.title ? '# ' + document.title + '\\n' : '') + location.href + '\\n\\n' + rows.join('\\n') + '\\n\\n' + body, refs, element_count: nodes.length };
      })()`);
      refMaps.set(command.tab_id, snapshot.refs);
      return { success: true, snapshot: snapshot.snapshot, element_count: snapshot.element_count };
    }
    case 'click':
    case 'type': {
      const ref = typeof payload.ref === 'string' ? payload.ref : '';
      const index = Number(ref.replace(/^@?e/, '')) - 1;
      const selector = refMaps.get(command.tab_id)?.[index];
      if (!Number.isInteger(index) || index < 0 || index >= 120 || !selector) throw new Error('Invalid or stale element reference; take a fresh snapshot');
      const result = await view.executeJavaScript<{ ok: boolean; error?: string; label?: string }>(`(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        if (!el || !el.getClientRects().length || el.disabled) return { ok: false, error: 'Element reference is stale; take a fresh snapshot' };
        if (${JSON.stringify(command.action)} === 'click') { el.click(); return { ok: true }; }
        if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement || el.isContentEditable)) return { ok: false, error: 'Target is not an editable field' };
        const value = ${JSON.stringify(typeof payload.text === 'string' ? payload.text.slice(0, 12000) : '')};
        if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) {
          const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')?.set;
          setter?.call(el, value);
        } else el.textContent = value;
        el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true }));
        return { ok: true };
      })()`);
      if (!result.ok) throw new Error(result.error || 'Browser action failed');
      refMaps.delete(command.tab_id);
      return command.action === 'click' ? { success: true, clicked: ref } : { success: true, typed: true, element: ref };
    }
    case 'scroll': {
      const direction = payload.direction === 'up' ? -500 : 500;
      await view.executeJavaScript(`window.scrollBy({ top: ${direction}, behavior: 'smooth' }); true`);
      return { success: true, scrolled: payload.direction };
    }
    case 'back':
      if (!view.canGoBack()) return { success: false, error: 'No previous page in history' };
      view.goBack();
      refMaps.delete(command.tab_id);
      return { success: true, url: view.getURL() };
    case 'press': {
      const key = typeof payload.key === 'string' ? payload.key : '';
      if (!['Enter', 'Tab', 'Escape', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Backspace', 'Delete'].includes(key)) throw new Error('Unsupported key');
      const ok = await view.executeJavaScript(`(() => { const target = document.activeElement || document.body; target.dispatchEvent(new KeyboardEvent('keydown', { key: ${JSON.stringify(key)}, bubbles: true })); target.dispatchEvent(new KeyboardEvent('keyup', { key: ${JSON.stringify(key)}, bubbles: true })); return true; })()`);
      return { success: Boolean(ok), pressed: key };
    }
    default: throw new Error('Unsupported browser action');
  }
}

// Runs inside the page: highlight what the pointer is over, resolve with the clicked element, Escape cancels.
const PICKER = `new Promise((resolve) => {
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;border:2px solid #c8963e;background:rgba(200,150,62,.15);border-radius:3px;transition:all .05s';
  document.documentElement.appendChild(box);
  const path = (el) => {
    const parts = [];
    for (; el && el.nodeType === 1 && parts.length < 6; el = el.parentElement) {
      if (el.id) { parts.unshift('#' + CSS.escape(el.id)); break; }
      let part = el.tagName.toLowerCase();
      const cls = [...el.classList].slice(0, 2).map((c) => '.' + CSS.escape(c)).join('');
      const siblings = el.parentElement ? [...el.parentElement.children].filter((c) => c.tagName === el.tagName) : [];
      part += cls || (siblings.length > 1 ? ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')' : '');
      parts.unshift(part);
    }
    return parts.join(' > ');
  };
  const xpath = (el) => {
    const parts = [];
    for (; el && el.nodeType === 1; el = el.parentElement) {
      if (el.id) { parts.unshift('*[@id="' + el.id.replace(/"/g, '&quot;') + '"]'); break; }
      const siblings = el.parentElement ? [...el.parentElement.children].filter((s) => s.tagName === el.tagName) : [];
      parts.unshift(el.tagName.toLowerCase() + (siblings.length > 1 ? '[' + (siblings.indexOf(el) + 1) + ']' : ''));
    }
    return '/' + parts.join('/');
  };
  const labelFor = (el) => {
    const labelled = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean).map((id) => document.getElementById(id)?.innerText || '').join(' ');
    return (labelled || el.getAttribute('aria-label') || el.getAttribute('alt') || el.getAttribute('title') || el.labels?.[0]?.innerText || el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 220);
  };
  const roleFor = (el) => el.getAttribute('role') || ({ A: 'link', BUTTON: 'button', INPUT: (el.type === 'checkbox' ? 'checkbox' : el.type === 'radio' ? 'radio' : el.type === 'submit' ? 'button' : 'textbox'), TEXTAREA: 'textbox', SELECT: 'combobox', IMG: 'img', NAV: 'navigation', MAIN: 'main', HEADER: 'banner', FOOTER: 'contentinfo' }[el.tagName] || '');
  const safeHtml = (el) => {
    const copy = el.cloneNode(true);
    for (const field of [copy, ...copy.querySelectorAll('input,textarea,select')]) {
      if (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement || field instanceof HTMLSelectElement) {
        field.removeAttribute('value'); field.removeAttribute('checked'); field.removeAttribute('selected');
        if (field instanceof HTMLTextAreaElement) field.textContent = '';
      }
    }
    return copy.outerHTML.slice(0, 1500);
  };
  const move = (e) => { const r = e.target.getBoundingClientRect(); Object.assign(box.style, { left: r.left + 'px', top: r.top + 'px', width: r.width + 'px', height: r.height + 'px' }); };
  const done = (value) => { removeEventListener('mousemove', move, true); removeEventListener('click', click, true); removeEventListener('keydown', key, true); box.remove(); resolve(value); };
  const click = (e) => {
    e.preventDefault(); e.stopPropagation();
    const el = e.target, r = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    const isFormControl = /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName);
    const attributes = Object.fromEntries([...el.attributes]
      .filter((attribute) => !isFormControl || !['value', 'checked', 'selected'].includes(attribute.name))
      .slice(0, 40).map((attribute) => [attribute.name, attribute.value.slice(0, 240)]));
    const context = el.closest('article,section,main,form,li,tr,dialog')?.innerText || '';
    done({ selector: path(el), xpath: xpath(el), tag: el.tagName.toLowerCase(), pageTitle: document.title,
      role: roleFor(el), accessibleName: labelFor(el), text: (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 300),
      contextText: context.trim().replace(/\\s+/g, ' ').slice(0, 500), attributes,
      computedStyle: { color: style.color, backgroundColor: style.backgroundColor, fontFamily: style.fontFamily, fontSize: style.fontSize, fontWeight: style.fontWeight, display: style.display },
      html: safeHtml(el), rect: { x: Math.max(0, r.left), y: Math.max(0, r.top), width: Math.max(1, r.width), height: Math.max(1, r.height) }, viewport: innerWidth });
  };
  const key = (e) => { if (e.key === 'Escape') { e.preventDefault(); done(null); } };
  addEventListener('mousemove', move, true); addEventListener('click', click, true); addEventListener('keydown', key, true);
})`;

const READ_ROOT_TOKENS = `(() => {
  const style = getComputedStyle(document.documentElement); const rows = [];
  for (let index = 0; index < style.length; index += 1) { const name = style.item(index); if (!name.startsWith('--')) continue;
    const value = style.getPropertyValue(name).trim(); if (value) rows.push({ name, value }); }
  return rows;
})()`;
const WRITE_ROOT_TOKEN = (name: string, value: string) => `(() => {
  const id = '__atlas_design_preview__'; let sheet = document.getElementById(id);
  if (!sheet) { sheet = document.createElement('style'); sheet.id = id; (document.head || document.documentElement).appendChild(sheet); }
  const rules = [...sheet.sheet?.cssRules ?? []].filter((rule) => rule.cssText.startsWith(':root'));
  const properties = new Map(); for (const rule of rules) for (const property of [...rule.style]) properties.set(property, rule.style.getPropertyValue(property));
  properties.set(${JSON.stringify(name)}, ${JSON.stringify(value)});
  sheet.textContent = ':root {' + [...properties].map(([key, val]) => key + ': ' + val + ' !important;').join('') + '}'; return true;
})()`;
const CLEAR_ROOT_PREVIEW = `document.getElementById('__atlas_design_preview__')?.remove(); true`;

interface Rect { x: number; y: number; width: number; height: number }

/**
 * Cut the picked element out of a full-page capture. The capture is in device pixels and the rect in CSS
 * pixels, so scale by how wide the capture is compared with the page's viewport; a little margin keeps context.
 */
async function cropElement(capture: string, rect: Rect, viewport: number): Promise<string> {
  const image = new Image();
  image.src = capture;
  await image.decode();
  const scale = image.naturalWidth / Math.max(1, viewport);
  const margin = 8;
  const x = Math.max(0, (rect.x - margin) * scale);
  const y = Math.max(0, (rect.y - margin) * scale);
  const width = Math.min(image.naturalWidth - x, (rect.width + margin * 2) * scale);
  const height = Math.min(image.naturalHeight - y, (rect.height + margin * 2) * scale);
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(width));
  canvas.height = Math.max(1, Math.round(height));
  const context = canvas.getContext('2d');
  context?.drawImage(image, x, y, width, height, 0, 0, canvas.width, canvas.height);
  if (context) {
    context.strokeStyle = '#d59a32';
    context.lineWidth = Math.max(3, Math.round(scale * 3));
    context.strokeRect(context.lineWidth / 2, context.lineWidth / 2, canvas.width - context.lineWidth, canvas.height - context.lineWidth);
  }
  return canvas.toDataURL('image/png');
}

// Runs inside the page: drag a rectangle, resolve with it and the visible text it covers; Escape cancels.
const REGION = `new Promise((resolve) => {
  const layer = document.createElement('div');
  layer.style.cssText = 'position:fixed;inset:0;z-index:2147483647;cursor:crosshair;background:rgba(0,0,0,.04)';
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;border:2px dashed #c8963e;background:rgba(200,150,62,.12);pointer-events:none;display:none';
  layer.appendChild(box); document.documentElement.appendChild(layer);
  let start = null;
  const rect = (e) => ({ x: Math.min(start.x, e.clientX), y: Math.min(start.y, e.clientY), width: Math.abs(e.clientX - start.x), height: Math.abs(e.clientY - start.y) });
  const done = (value) => { layer.remove(); removeEventListener('keydown', key, true); resolve(value); };
  const key = (e) => { if (e.key === 'Escape') { e.preventDefault(); done(null); } };
  layer.addEventListener('mousedown', (e) => { e.preventDefault(); start = { x: e.clientX, y: e.clientY }; box.style.display = 'block'; Object.assign(box.style, { left: start.x + 'px', top: start.y + 'px', width: '0', height: '0' }); });
  layer.addEventListener('mousemove', (e) => { if (!start) return; const r = rect(e); Object.assign(box.style, { left: r.x + 'px', top: r.y + 'px', width: r.width + 'px', height: r.height + 'px' }); });
  layer.addEventListener('mouseup', (e) => {
    if (!start) return;
    const r = rect(e);
    if (r.width < 8 || r.height < 8) { start = null; box.style.display = 'none'; return; }
    layer.remove();
    const texts = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node && texts.join(' ').length < 600; node = walker.nextNode()) {
      const text = node.textContent.trim(); if (!text) continue;
      const range = document.createRange(); range.selectNodeContents(node); const b = range.getBoundingClientRect();
      if (b.right > r.x && b.left < r.x + r.width && b.bottom > r.y && b.top < r.y + r.height) texts.push(text);
    }
    done({ rect: r, text: texts.join(' ').slice(0, 600), viewport: innerWidth });
  });
  addEventListener('keydown', key, true);
})`;

const normalize = (value: string) => {
  const text = value.trim();
  if (!text) return '';
  // `file:` is deliberately not accepted here: the panel renders untrusted pages in a
  // <webview>, and a local file URL would expose the user's filesystem to that guest.
  if (/^https?:/i.test(text)) return text;
  if (/^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(text)) return `http://${text}`;
  if (/^[\w-]+(\.[\w-]+)+(:\d+)?(\/|$)/.test(text)) return `https://${text}`;
  return `https://www.bing.com/search?q=${encodeURIComponent(text)}`;
};

/** The only schemes a browser <webview> may load: web pages and the blank page. */
const isWebviewUrl = (value: string) => /^(https?:|about:blank(?:[?#]|$))/i.test(value);

function localDocumentKind(file: File): 'html' | 'pdf' | 'image' | 'video' | null {
  if (/\.html?$/i.test(file.name)) return 'html';
  if (file.type === 'application/pdf' || /\.pdf$/i.test(file.name)) return 'pdf';
  if (file.type.startsWith('image/') || /\.(png|jpe?g|gif|webp|svg|bmp|avif)$/i.test(file.name)) return 'image';
  if (file.type.startsWith('video/') || /\.(mp4|webm|ogv|ogg|mov|m4v)$/i.test(file.name)) return 'video';
  return null;
}

function safeNavigation(view?: BrowserViewSurface): { back: boolean; forward: boolean } {
  if (!view) return { back: false, forward: false };
  try { return { back: view.canGoBack(), forward: view.canGoForward() }; }
  catch { return { back: false, forward: false }; }
}

/**
 * A browser next to the conversation for checking what the Agent built.
 * Pages run in their own session with no access to Atlas; picking an element hands its details to the composer.
 */
/** ZCode keeps a 32-tab in-process ceiling; the same bound protects the main-process host. */
const MAX_BROWSER_TABS = BROWSER_HOST_MAX_TABS;

/** Main-process host bridge when this window's preload exposes one (main window only). */
const desktopBrowserHost = (): BrowserHostApi | null =>
  typeof window === 'undefined' ? null : window.atlasDesktop?.browserHost ?? null;

export default function BrowserPanel({ url, onUrl, suggestions, onPick, onToast, onAsk, workspace, apiBaseUrl, runId, events }: {
  url: string;
  onUrl: (url: string) => void;
  /** Local servers the Agent mentioned, offered as one-click targets. */
  suggestions: string[];
  onPick: (picked: PickedElement) => void;
  onToast: (text: string) => void;
  /** Hand a request to Atlas, e.g. to summarise the open page. */
  onAsk?: (text: string) => void;
  /** Active conversation/worktree workspace; browser artifact events are accepted only for this root. */
  workspace?: string | null;
  /** X2 操作录制：后端地址；给了才显示底部的录制区。 */
  apiBaseUrl?: string;
  /** 活动任务的 runId / 事件流；缺省时录制面板自己从全局事件流取。 */
  runId?: string;
  events?: AgentEvent[];
}) {
  const [tabs, setTabs] = useState<BrowserTab[]>(() => {
    // Never seed a page with file:/javascript:/data: even if a stale or hostile
    // caller supplied one; the host also refuses about:blank, so keep it blank there.
    const initialUrl = isWebviewUrl(url) && (!desktopBrowserHost() || /^https?:/i.test(url)) ? url : '';
    return [{ id: 0, initialUrl, url: initialUrl, address: initialUrl, title: tabTitle(initialUrl), zoom: 1, lastActivatedAt: Date.now() }];
  });
  const [activeTabId, setActiveTabId] = useState(0);
  const activeTab = tabs.find((tab) => tab.id === activeTabId) ?? tabs[0];
  const activeOrigin = (() => { try { return activeTab?.url ? new URL(activeTab.url).origin : ''; } catch { return ''; } })();
  // Main-process host when the preload exposes it (main window only). Everything
  // below uses this single switch; the <webview> path remains for web/non-main windows.
  const hostBridgeRef = useRef<BrowserHostApi | null>(desktopBrowserHost());
  const [hostMode, setHostMode] = useState(Boolean(hostBridgeRef.current));
  const hostModeRef = useRef(hostMode);
  hostModeRef.current = hostMode;
  const [hostRevision, setHostRevision] = useState(0);
  const hostTabsRef = useRef(new Map<number, BrowserHostTab>());
  const hostTabIdRef = useRef(new Map<number, string>());
  const hostLocalIdRef = useRef(new Map<string, number>());
  const hostViewProxiesRef = useRef(new Map<number, HostViewProxy>());
  const hostAdoptedRef = useRef(false);
  const stageBoundsRef = useRef<BrowserHostBounds>({ x: 0, y: 0, width: 0, height: 0 });
  const hostSyncRef = useRef<(state: BrowserHostState, event?: BrowserHostEvent) => void>(() => undefined);
  const liveWebviewTabIds = new Set(tabs
    .filter((tab) => tab.initialUrl)
    .sort((left, right) => right.lastActivatedAt - left.lastActivatedAt)
    .slice(0, MAX_LIVE_WEBVIEWS)
    .map((tab) => tab.id));
  const liveTabIds = hostMode
    ? new Set([...hostTabsRef.current.entries()].filter(([, hostTab]) => hostTab.live).map(([localId]) => localId))
    : liveWebviewTabIds;
  const [loadingTabs, setLoadingTabs] = useState<Set<number>>(() => new Set());
  const [loadErrors, setLoadErrors] = useState<Record<number, { code: number; description: string; kind: BrowserFailureKind }>>({});
  const [nav, setNav] = useState({ back: false, forward: false });
  const [sitePermissions, setSitePermissions] = useState<{ origin: string; permissions: Record<string, string> } | null>(null);
  const [siteGrants, setSiteGrants] = useState<Record<string, boolean>>({});
  const [claimedTabs, setClaimedTabs] = useState<Record<number, boolean>>({});
  const panelIdRef = useRef<string>(`browser-panel-${Math.random().toString(36).slice(2)}`);
  const commandPollBusyRef = useRef(false);
  const userTabElementRefs = useRef(new Map<string, string[]>());
  const locallyReleasedTabIdsRef = useRef(new Set<string>());
  const activeUserCommandRef = useRef<{ tab_id: string; command_id: string } | null>(null);
  const [picking, setPicking] = useState<'' | 'element' | 'region'>('');
  const [pendingPick, setPendingPick] = useState<PickedElement | null>(null);
  const [designOpen, setDesignOpen] = useState(false);
  const [designTokens, setDesignTokens] = useState<DesignToken[]>([]);
  const [designPatches, setDesignPatches] = useState<DesignTokenPatch[]>([]);
  const [designInspection, setDesignInspection] = useState<ElementInspection | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState('');
  const [applyPlan, setApplyPlan] = useState<DesignApplyPlan | null>(null);
  const [pendingEdits, setPendingEdits] = useState<DesignEdit[]>([]);
  const [applyError, setApplyError] = useState('');
  const [applyStatus, setApplyStatus] = useState('');
  const [applying, setApplying] = useState(false);
  const [lastTransaction, setLastTransaction] = useState('');
  const [signalsOn, setSignalsOn] = useState(false);
  const [signalTimeline, setSignalTimeline] = useState<PageSignalEvent[]>([]);
  const [signalSummary, setSignalSummary] = useState<PageSignalSummary | null>(null);
  const [signalError, setSignalError] = useState('');
  const signalTimerRef = useRef<number | null>(null);
  const signalSessionRef = useRef('');
  const signalBusyRef = useRef(false);
  const signalsOnRef = useRef(false);
  const designBaseTokensRef = useRef<DesignToken[]>([]);
  const inspectSessionRef = useRef(0);
  const [annotation, setAnnotation] = useState('');
  const [localFile, setLocalFile] = useState<File | null>(null);
  const [localFileUrl, setLocalFileUrl] = useState('');
  const [findOpen, setFindOpen] = useState(false);
  const [findText, setFindText] = useState('');
  const [findCount, setFindCount] = useState({ activeMatchOrdinal: 0, matches: 0 });
  const findInputRef = useRef<HTMLInputElement | null>(null);
  const localFileInput = useRef<HTMLInputElement | null>(null);
  const addressInputRef = useRef<HTMLInputElement | null>(null);
  const tabsRef = useRef(tabs);
  const activeTabIdRef = useRef(activeTabId);
  const onUrlRef = useRef(onUrl);
  const onToastRef = useRef(onToast);
  const lastReportedUrlRef = useRef(url);
  const lastPanelSyncRef = useRef({ runId: '', sequence: -1 });
  const lastBrowserArtifactRef = useRef({ runId: '', sequence: -1 });
  const nextTabIdRef = useRef(1);
  const viewRefs = useRef(new Map<number, BrowserViewSurface>());
  const readyWebviewsRef = useRef(new Set<number>());
  const boundViewRefs = useRef(new Map<number, { view: WebviewElement; listeners: Array<[string, EventListener]> }>());
  const zoomGestureRef = useRef<(id: number, event: Event) => void>(() => undefined);
  const webviewRefCallbacks = useRef(new Map<number, (node: Element | null) => void>());
  const tabButtonRefs = useRef(new Map<number, HTMLButtonElement>());
  const tabButtonRefCallbacks = useRef(new Map<number, (node: HTMLButtonElement | null) => void>());
  tabsRef.current = tabs;
  activeTabIdRef.current = activeTabId;
  onUrlRef.current = onUrl;
  onToastRef.current = onToast;
  const reportUrlRef = useRef<(next: string) => void>(() => undefined);
  reportUrlRef.current = (next) => { lastReportedUrlRef.current = next; onUrlRef.current(next); };
  const bindWebviewRef = useRef<(id: number, node: Element | null) => void>(() => undefined);
  bindWebviewRef.current = (id, node) => {
    const existing = boundViewRefs.current.get(id);
    if (existing) {
      for (const [name, listener] of existing.listeners) existing.view.removeEventListener(name, listener);
      boundViewRefs.current.delete(id);
    }
    if (!node) { viewRefs.current.delete(id); readyWebviewsRef.current.delete(id); userTabElementRefs.current.delete(`${panelIdRef.current}:${id}`); return; }
    const view = node as WebviewElement;
    viewRefs.current.set(id, view);
    const sync = () => {
      if (!readyWebviewsRef.current.has(id)) return;
      let current = '';
      try { current = view.getURL(); } catch { return; }
      if (!current) return;
      setTabs((previous) => previous.map((tab) => tab.id === id ? { ...tab, url: current, address: current } : tab));
      if (activeTabIdRef.current === id) {
        setNav(safeNavigation(view));
        reportUrlRef.current(current);
      }
    };
    const start = () => {
      setLoadingTabs((previous) => new Set(previous).add(id));
      setLoadErrors((previous) => { if (!previous[id]) return previous; const next = { ...previous }; delete next[id]; return next; });
    };
    const stop = () => {
      setLoadingTabs((previous) => { const next = new Set(previous); next.delete(id); return next; });
      const current = tabsRef.current.find((tab) => tab.id === id);
      if (current && readyWebviewsRef.current.has(id)) { try { view.setZoomFactor(current.zoom); } catch { /* guest may be tearing down */ } }
      sync();
    };
    const failed = (event: Event) => {
      const detail = event as Event & { errorCode?: number; errorDescription?: string; isMainFrame?: boolean };
      if (detail.isMainFrame && detail.errorCode !== -3) {
        const code = detail.errorCode ?? 0;
        const description = detail.errorDescription ?? `Chromium error ${code}`;
        setLoadErrors((previous) => ({ ...previous, [id]: { code, description, kind: classifyBrowserFailure(code, description) } }));
      }
    };
    const title = (event: Event) => {
      const detail = event as Event & { title?: string };
      if (detail.title) setTabs((previous) => previous.map((tab) => tab.id === id ? { ...tab, title: detail.title! } : tab));
    };
    const found = (event: Event) => {
      const result = (event as Event & { result?: { activeMatchOrdinal: number; matches: number } }).result;
      if (result && activeTabIdRef.current === id) setFindCount(result);
    };
    const zoomGesture = (event: Event) => zoomGestureRef.current(id, event);
    const ready = () => {
      readyWebviewsRef.current.add(id);
      void view.executeJavaScript<{ origin: string; permissions: Record<string, string> }>(SITE_PERMISSION_QUERY)
        .then((result) => {
          if (activeTabIdRef.current === id && result?.origin) setSitePermissions(result);
        })
        .catch(() => undefined);
      if (activeTabIdRef.current !== id) return;
      try { window.atlasDesktop?.setBrowserAddressShortcutWebContents?.(view.getWebContentsId()); } catch { /* guest not initialized yet */ }
      setNav(safeNavigation(view));
    };
    const listeners: Array<[string, EventListener]> = [
      ['did-start-loading', start], ['did-stop-loading', stop], ['did-navigate', sync],
      ['did-navigate-in-page', sync], ['did-fail-load', failed], ['page-title-updated', title], ['found-in-page', found], ['dom-ready', ready],
      ['keydown', zoomGesture],
    ];
    for (const [name, listener] of listeners) view.addEventListener(name, listener);
    boundViewRefs.current.set(id, { view, listeners });
  };
  const getWebviewRef = (id: number) => {
    let callback = webviewRefCallbacks.current.get(id);
    if (!callback) {
      callback = (node) => bindWebviewRef.current(id, node);
      webviewRefCallbacks.current.set(id, callback);
    }
    return callback;
  };
  const getTabButtonRef = (id: number) => {
    let callback = tabButtonRefCallbacks.current.get(id);
    if (!callback) {
      callback = (node) => {
        if (node) tabButtonRefs.current.set(id, node);
        else tabButtonRefs.current.delete(id);
      };
      tabButtonRefCallbacks.current.set(id, callback);
    }
    return callback;
  };
  /**
   * Reconcile the main-process tab list into the panel's tab state. Host tab ids are
   * the panel's numeric ids whenever the panel created the tab, so agent/user command
   * tab_ids keep working in both modes; externally created tabs get a local id.
   */
  const syncHostState = (state: BrowserHostState, event?: BrowserHostEvent) => {
    const previous = tabsRef.current;
    const previousById = new Map(previous.map((tab) => [tab.id, tab] as const));
    const incoming = new Set(state.tabs.map((tab) => tab.id));
    const nextTabs: BrowserTab[] = [];
    const adopting = !hostAdoptedRef.current;
    let hostActiveLocal: number | undefined;
    for (const hostTab of state.tabs) {
      let localId = hostLocalIdRef.current.get(hostTab.id);
      if (localId === undefined) {
        const numeric = /^\d{1,9}$/.test(hostTab.id) ? Number(hostTab.id) : Number.NaN;
        const free = Number.isInteger(numeric) && !nextTabs.some((tab) => tab.id === numeric);
        localId = free ? numeric : nextTabIdRef.current++;
        if (localId >= nextTabIdRef.current) nextTabIdRef.current = localId + 1;
        hostLocalIdRef.current.set(hostTab.id, localId);
        hostTabIdRef.current.set(localId, hostTab.id);
      }
      const mappedId = localId;
      hostTabsRef.current.set(mappedId, hostTab);
      const old = previousById.get(mappedId);
      const navigated = !old || event?.type === 'navigated' || event?.type === 'created';
      const tab: BrowserTab = old ? {
        ...old,
        initialUrl: old.initialUrl || hostTab.url,
        url: hostTab.url || old.url,
        address: navigated ? (hostTab.url || old.address) : old.address,
        title: hostTab.title || old.title,
      } : {
        id: mappedId,
        initialUrl: hostTab.url,
        url: hostTab.url,
        address: hostTab.url,
        title: hostTab.title || tabTitle(hostTab.url),
        zoom: 1,
        lastActivatedAt: Date.now(),
      };
      nextTabs.push(tab);
      let proxy = hostViewProxiesRef.current.get(mappedId);
      if (!proxy) {
        proxy = new HostViewProxy(hostBridgeRef.current!, hostTab.id, () => hostTabsRef.current.get(mappedId));
        hostViewProxiesRef.current.set(mappedId, proxy);
      }
      viewRefs.current.set(mappedId, proxy);
      if (hostTab.live) readyWebviewsRef.current.add(mappedId);
      else readyWebviewsRef.current.delete(mappedId);
      if (hostTab.id === state.activeId) hostActiveLocal = mappedId;
    }
    // Local tabs that never reached the host (blank "new tab", or a failed create)
    // stay visible; on first adoption their single bootstrap blank gives way to the
    // host's resident tabs.
    for (const tab of previous) {
      if (hostTabIdRef.current.has(tab.id)) continue;
      if (adopting && state.tabs.length > 0
        && (!tab.initialUrl || state.tabs.some((hostTab) => hostTab.url === tab.initialUrl))) continue;
      if (!nextTabs.some((candidate) => candidate.id === tab.id)) nextTabs.push(tab);
    }
    for (const [localId, hostId] of [...hostTabIdRef.current.entries()]) {
      if (incoming.has(hostId)) continue;
      hostTabIdRef.current.delete(localId);
      hostLocalIdRef.current.delete(hostId);
      hostTabsRef.current.delete(localId);
      hostViewProxiesRef.current.delete(localId);
      viewRefs.current.delete(localId);
      readyWebviewsRef.current.delete(localId);
    }
    if (!nextTabs.length) {
      nextTabs.push({
        id: nextTabIdRef.current++, initialUrl: '', url: '', address: '',
        title: t("新标签页"), zoom: 1, lastActivatedAt: Date.now(),
      });
    }
    tabsRef.current = nextTabs;
    setTabs(nextTabs);
    const loading = new Set<number>();
    for (const [localId, hostTab] of hostTabsRef.current) if (hostTab.loading) loading.add(localId);
    setLoadingTabs(loading);

    const followActive = adopting
      || event?.type === 'activated'
      || event?.type === 'closed'
      || (event?.type === 'created' && event.tabId === state.activeId);
    let nextActive = activeTabIdRef.current;
    if (!nextTabs.some((tab) => tab.id === nextActive)) nextActive = nextTabs[0].id;
    if (hostActiveLocal !== undefined && followActive) nextActive = hostActiveLocal;
    if (nextActive !== activeTabIdRef.current) {
      activeTabIdRef.current = nextActive;
      setActiveTabId(nextActive);
    }
    const activeHostId = hostTabIdRef.current.get(nextActive);
    const activeHostTab = activeHostId ? state.tabs.find((tab) => tab.id === activeHostId) : undefined;
    if (activeHostTab) setNav({ back: activeHostTab.canGoBack, forward: activeHostTab.canGoForward });
    if (event?.type === 'navigated' && event.url && event.tabId) {
      const localId = hostLocalIdRef.current.get(event.tabId);
      if (localId !== undefined && localId === activeTabIdRef.current) reportUrlRef.current(event.url);
    }
    if (event?.type === 'loading' && event.loading && event.tabId) {
      const localId = hostLocalIdRef.current.get(event.tabId);
      if (localId !== undefined) {
        setLoadErrors((previousErrors) => {
          if (!previousErrors[localId]) return previousErrors;
          const nextErrors = { ...previousErrors };
          delete nextErrors[localId];
          return nextErrors;
        });
      }
    }
    if (event?.type === 'failed' && event.error && event.tabId) {
      const localId = hostLocalIdRef.current.get(event.tabId);
      if (localId !== undefined) {
        setLoadErrors((previousErrors) => ({
          ...previousErrors,
          [localId]: {
            code: event.error!.code,
            description: event.error!.description,
            kind: classifyBrowserFailure(event.error!.code, event.error!.description),
          },
        }));
      }
    }
    if (event?.type === 'find' && event.find && event.tabId) {
      const localId = hostLocalIdRef.current.get(event.tabId);
      if (localId !== undefined && localId === activeTabIdRef.current) setFindCount(event.find);
    }
    if (event?.type === 'blocked' && event.blocked) {
      onToastRef.current(t("已阻止不安全的浏览器导航。"));
    }
    hostAdoptedRef.current = true;
    setHostRevision((value) => value + 1);
  };
  hostSyncRef.current = syncHostState;
  useEffect(() => {
    const bridge = hostBridgeRef.current;
    if (!bridge) return;
    let disposed = false;
    const unsubscribe = bridge.onEvent((event) => {
      if (disposed || !hostModeRef.current) return;
      hostSyncRef.current(event, event);
    });
    void bridge.list().then((result) => {
      if (disposed) return;
      if (!result.ok) { setHostMode(false); return; }
      hostSyncRef.current(result);
      setHostMode(true);
      // Tabs that existed before the host adopted them (the URL prop on first open)
      // still need a real view.
      for (const tab of tabsRef.current) {
        if (!tab.initialUrl || hostTabIdRef.current.has(tab.id)) continue;
        void bridge.create({
          id: String(tab.id), url: tab.initialUrl, source: 'user', activate: tab.id === activeTabIdRef.current,
        }).then((created) => { if (!created.ok) onToastRef.current(created.message); }).catch(() => undefined);
      }
    }).catch(() => { if (!disposed) setHostMode(false); });
    return () => {
      disposed = true;
      unsubscribe();
      void bridge.bounds(stageBoundsRef.current, false).catch(() => undefined);
    };
  }, []);
  useEffect(() => {
    if (!hostMode) return;
    const bridge = hostBridgeRef.current;
    if (!bridge) return;
    const hostId = hostTabIdRef.current.get(activeTabId);
    if (hostId) void bridge.activate(hostId).catch(() => undefined);
    else void bridge.bounds(stageBoundsRef.current, false).catch(() => undefined);
  }, [hostMode, activeTabId]);
  const [device, setDevice] = useState<Device>('fit');
  const [recorderOpen, setRecorderOpen] = useState(false);
  const [userRecordingId, setUserRecordingId] = useState<string | null>(null);
  const [recordedUserSteps, setRecordedUserSteps] = useState<BrowserStepView[]>([]);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const [stage, setStage] = useState({ width: 0, height: 0 });
  const [zoomBannerTab, setZoomBannerTab] = useState<number | null>(null);
  const zoomBannerTimerRef = useRef<number | null>(null);
  useEffect(() => {
    const node = stageRef.current;
    if (!node) return;
    const observer = new ResizeObserver(([entry]) => setStage({ width: entry.contentRect.width, height: entry.contentRect.height }));
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  /**
   * Keep the main-process child view over the stage only. Hiding the panel (the
   * Inspector uses display:none) or a local-file preview reports a zero/absent
   * rect and detaches the view without destroying the page.
   */
  useEffect(() => {
    if (!hostMode) return;
    const bridge = hostBridgeRef.current;
    const node = stageRef.current;
    if (!bridge || !node) return;
    const send = () => {
      const rect = node.getBoundingClientRect();
      const bounds: BrowserHostBounds = {
        x: Math.round(rect.left),
        y: Math.round(rect.top),
        width: Math.max(0, Math.round(rect.width)),
        height: Math.max(0, Math.round(rect.height)),
      };
      stageBoundsRef.current = bounds;
      const hostId = hostTabIdRef.current.get(activeTabIdRef.current);
      const activeError = loadErrors[activeTabIdRef.current];
      const visible = Boolean(hostId) && bounds.width > 0 && bounds.height > 0 && !localFile && !activeError;
      void bridge.bounds(bounds, visible).catch(() => undefined);
    };
    const observer = new ResizeObserver(send);
    observer.observe(node);
    window.addEventListener('resize', send);
    // Any ancestor can scroll/move the stage without resizing it.
    window.addEventListener('scroll', send, true);
    const frame = window.requestAnimationFrame(send);
    return () => {
      window.cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener('resize', send);
      window.removeEventListener('scroll', send, true);
    };
  }, [hostMode, hostRevision, activeTabId, localFile, loadErrors]);
  const desktop = typeof window !== 'undefined' && Boolean(window.atlasDesktop);

  const closeFind = () => {
    viewRefs.current.get(activeTabIdRef.current)?.stopFindInPage('clearSelection');
    setFindOpen(false);
    setFindText('');
    setFindCount({ activeMatchOrdinal: 0, matches: 0 });
  };
  const searchPage = (query: string, forward = true, findNext = false) => {
    setFindText(query);
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!query.trim() || !view) {
      view?.stopFindInPage('clearSelection');
      setFindCount({ activeMatchOrdinal: 0, matches: 0 });
      return;
    }
    if (!readyWebviewsRef.current.has(activeTabIdRef.current)) return;
    try { view.findInPage(query, { forward, findNext, matchCase: false }); } catch { /* guest is navigating */ }
  };
  useEffect(() => {
    const open = () => { setFindOpen(true); window.requestAnimationFrame(() => { findInputRef.current?.focus(); findInputRef.current?.select(); }); };
    const onKey = (event: globalThis.KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f') { event.preventDefault(); open(); }
    };
    const unregisterEscape = findOpen ? registerEscapeHandler('browser:find', ESCAPE_PRIORITY.narrowOverlay, closeFind) : undefined;
    const onFind = () => open();
    const unsubscribe = window.atlasDesktop?.onBrowserFind?.(onFind);
    document.addEventListener('keydown', onKey, true);
    window.addEventListener('atlas:browser-find', onFind);
    return () => { unregisterEscape?.(); unsubscribe?.(); document.removeEventListener('keydown', onKey, true); window.removeEventListener('atlas:browser-find', onFind); };
  }, [findOpen]);

  useEffect(() => {
    if (!userRecordingId || !apiBaseUrl) {
      for (const view of viewRefs.current.values()) {
        const id = [...viewRefs.current.entries()].find(([, candidate]) => candidate === view)?.[0];
        if (id === undefined || !readyWebviewsRef.current.has(id)) continue;
        try { void view.executeJavaScript(USER_RECORDER_REMOVE).catch(() => undefined); }
        catch { /* A newly mounted webview has no guest process until dom-ready. */ }
      }
      return;
    }
    let stale = false;
    let busy = false;
    let lastUrl = '';
    const record = async (step: { action: string; url?: string; selector?: string; target?: string; value?: string; password_field?: boolean }) => {
      if (stale) return;
      try {
        const result = await api<{ step: { index: number; action: string; description?: string; params?: Record<string, unknown>; site?: string } }>(
          apiBaseUrl, `/api/browser/recordings/${encodeURIComponent(userRecordingId)}/steps`, { method: 'POST', json: step },
        );
        const saved = result.step;
        setRecordedUserSteps((items) => [...items, {
          id: `user-recording-${saved.index}-${Date.now()}`, index: saved.index + 1,
          action: saved.action, target: String(saved.params?.target ?? saved.description ?? ''), url: String(saved.site ?? step.url ?? ''),
        }]);
      } catch { /* an already stopped recording no longer accepts page events */ }
    };
    const poll = async () => {
      if (stale || busy) return;
      const view = viewRefs.current.get(activeTabIdRef.current);
      if (!view || !readyWebviewsRef.current.has(activeTabIdRef.current)) return;
      busy = true;
      try {
        const url = view.getURL();
        if (url && url !== lastUrl) {
          lastUrl = url;
          await record({ action: 'navigate', url });
          window.setTimeout(() => { void record({ action: 'wait', url, target: '页面加载完成' }); }, 700);
        }
        await view.executeJavaScript(USER_RECORDER_INSTALL);
        const rows = await view.executeJavaScript<Array<{ action: string; url?: string; selector?: string; target?: string; value?: string; password_field?: boolean }>>(USER_RECORDER_READ);
        if (Array.isArray(rows)) for (const row of rows) await record(row);
      } catch { /* Some browser pages block script access; continue recording other pages. */ }
      finally { busy = false; }
    };
    const timer = window.setInterval(() => { void poll(); }, 800);
    void poll();
    return () => { stale = true; window.clearInterval(timer); };
  }, [apiBaseUrl, userRecordingId, activeTabId]);

  useEffect(() => {
    if (!localFile) { setLocalFileUrl(''); return; }
    const objectUrl = URL.createObjectURL(localFile);
    setLocalFileUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [localFile]);

  const navigateTabRef = useRef<(id: number, raw: string, notify?: boolean) => void>(() => undefined);
  navigateTabRef.current = (id, raw, notify = true) => {
    const next = normalize(raw);
    if (!next || !isWebviewUrl(next)) return;
    const tab = tabsRef.current.find((item) => item.id === id);
    if (!tab) return;
    if (id === activeTabIdRef.current && designOpen) closeDesignInspector();
    setLocalFile(null);
    setPendingPick(null);
    if (findOpen) closeFind();
    setTabs((previous) => previous.map((item) => item.id === id ? {
      ...item, url: next, address: next, initialUrl: item.initialUrl || next,
      title: tabTitle(next),
    } : item));
    const bridge = hostModeRef.current ? hostBridgeRef.current : null;
    if (bridge) {
      const hostId = hostTabIdRef.current.get(id);
      if (hostId) {
        void bridge.navigate(hostId, next)
          .then((result) => { if (!result.ok) onToastRef.current(result.message); })
          .catch(() => undefined);
      } else {
        void bridge.create({ id: String(id), url: next, source: 'user', activate: id === activeTabIdRef.current })
          .then((result) => { if (!result.ok) onToastRef.current(result.message); })
          .catch(() => undefined);
      }
    } else if (tab.initialUrl) {
      try { void viewRefs.current.get(id)?.loadURL(next).catch(() => undefined); }
      catch { /* A just-mounted guest starts from its `src`; Electron throws before dom-ready. */ }
    }
    if (notify && activeTabIdRef.current === id) reportUrlRef.current(next);
  };
  useEffect(() => {
    if (url === lastReportedUrlRef.current) return;
    lastReportedUrlRef.current = url;
    if (url) navigateTabRef.current(activeTabIdRef.current, url, false);
  }, [url]);
  useEffect(() => {
    const eventRunId = runId ?? '';
    if (lastPanelSyncRef.current.runId !== eventRunId) lastPanelSyncRef.current = { runId: eventRunId, sequence: -1 };
    const syncs = events
      ?.filter((event) => event.type === 'browser.panel.sync' && (!runId || event.runId === runId)
        && event.sequence > lastPanelSyncRef.current.sequence)
      .sort((left, right) => left.sequence - right.sequence) ?? [];
    if (!syncs.length) return;

    const latest = syncs[syncs.length - 1];
    for (const event of syncs) lastPanelSyncRef.current.sequence = event.sequence;
    const nextUrl = typeof latest.data.url === 'string' ? latest.data.url : '';
    // Backend-driven panel sync must be a real web page: file:/javascript:/about:blank
    // are never loaded from an untrusted event.
    if (!nextUrl || !/^https?:/i.test(nextUrl)) return;

    const activeId = activeTabIdRef.current;
    const tab = tabsRef.current.find((item) => item.id === activeId);
    const title = typeof latest.data.title === 'string' && latest.data.title ? latest.data.title : tabTitle(nextUrl);
    setLocalFile(null);
    setPendingPick(null);
    if (findOpen) closeFind();
    setTabs((previous) => previous.map((item) => item.id === activeId
      ? { ...item, initialUrl: item.initialUrl || nextUrl, url: nextUrl, address: nextUrl, title }
      : item));
    if (tab?.url !== nextUrl) {
      if (hostModeRef.current && hostBridgeRef.current) {
        const bridge = hostBridgeRef.current;
        const hostId = hostTabIdRef.current.get(activeId);
        if (hostId) void bridge.navigate(hostId, nextUrl).catch(() => undefined);
        else void bridge.create({ id: String(activeId), url: nextUrl, source: 'user', activate: true }).catch(() => undefined);
      } else {
        void viewRefs.current.get(activeId)?.loadURL(nextUrl).catch(() => undefined);
      }
    }
    setNav({ back: false, forward: false });
    reportUrlRef.current(nextUrl);
  }, [events, runId]);
  useEffect(() => {
    if (!runId || !workspace) return;
    if (lastBrowserArtifactRef.current.runId !== runId) lastBrowserArtifactRef.current = { runId, sequence: -1 };
    const artifacts = events
      ?.filter((event) => event.type === 'browser.artifact' && event.runId === runId
        && event.sequence > lastBrowserArtifactRef.current.sequence)
      .sort((left, right) => left.sequence - right.sequence) ?? [];
    if (!artifacts.length) return;

    for (const event of artifacts) {
      lastBrowserArtifactRef.current.sequence = event.sequence;
      const eventWorkspace = typeof event.data.workspace === 'string' ? event.data.workspace : '';
      const artifactPath = typeof event.data.artifact_path === 'string' ? event.data.artifact_path : '';
      if (!eventWorkspace || !sameWorkspace(eventWorkspace, workspace)
        || !/^artifacts\/browser\/[a-f0-9]{32}\.png$/i.test(artifactPath)) continue;

      const artifactUrl = backend.rawFileUrl(workspace, artifactPath);
      const activeId = activeTabIdRef.current;
      navigateTabRef.current(activeId, artifactUrl);
      setTabs((previous) => previous.map((tab) => tab.id === activeId
        ? { ...tab, title: t(`截图 · ${artifactPath.slice(18)}`) }
        : tab));
    }
  }, [events, runId, workspace]);
  useEffect(() => {
    if (activeTab) {
      const view = viewRefs.current.get(activeTab.id);
      setNav(safeNavigation(view));
    }
  }, [activeTabId, activeTab?.id, hostRevision]);
  useEffect(() => {
    let cancelled = false;
    const currentUrl = activeTab?.url ?? '';
    if (!/^https?:/i.test(currentUrl)) { setSitePermissions(null); return; }
    setSitePermissions(null);
    const view = viewRefs.current.get(activeTabId);
    if (!view || !readyWebviewsRef.current.has(activeTabId)) return;
    void view.executeJavaScript<{ origin: string; permissions: Record<string, string> }>(SITE_PERMISSION_QUERY)
      .then((result) => { if (!cancelled && result?.origin) setSitePermissions(result); })
      .catch(() => { if (!cancelled) setSitePermissions(null); });
    return () => { cancelled = true; };
  }, [activeTabId, activeTab?.url, hostRevision]);
  useEffect(() => {
    if (designOpen) closeDesignInspector();
    // Navigation invalidates the current root-token snapshot.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTabId, activeTab?.url]);
  useEffect(() => () => {
    for (const view of viewRefs.current.values()) {
      void view.executeJavaScript(CLEAR_ROOT_PREVIEW).catch(() => undefined);
      void view.executeJavaScript(ELEMENT_INSPECTOR_CLEANUP).catch(() => undefined);
      void view.executeJavaScript(PAGE_SIGNALS_STOP).catch(() => undefined);
    }
    if (signalTimerRef.current !== null) window.clearInterval(signalTimerRef.current);
    const session = signalSessionRef.current;
    if (apiBaseUrl && session) {
      void api(apiBaseUrl, `/api/forge/design/signals/${encodeURIComponent(session)}`, { method: 'DELETE' }).catch(() => undefined);
    }
    signalSessionRef.current = '';
    signalsOnRef.current = false;
  }, [apiBaseUrl]);

  useEffect(() => {
    if (!apiBaseUrl) return;
    const panelId = panelIdRef.current;
    const sync = async () => {
      try {
        const result = await api<{ tabs: Array<{ tab_id: string; agent_claimed: boolean }> }>(apiBaseUrl, '/api/browser/user-tabs');
        if (cancelled) return;
        const prefix = `${panelId}:`;
        const states: Record<number, boolean> = {};
        for (const item of result.tabs) {
          if (!item.tab_id.startsWith(prefix)) continue;
          const id = Number(item.tab_id.slice(prefix.length));
          if (Number.isInteger(id)) {
            states[id] = item.agent_claimed;
            if (item.agent_claimed) locallyReleasedTabIdsRef.current.delete(item.tab_id);
          }
        }
        setClaimedTabs(states);
      } catch { /* the backend may still be starting */ }
    };
    let cancelled = false;
    const timer = window.setInterval(() => { void sync(); }, 700);
    void sync();
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [apiBaseUrl]);

  useEffect(() => {
    if (!apiBaseUrl) return;
    let stopped = false;
    let timer = 0;
    const poll = async () => {
      if (stopped || commandPollBusyRef.current) return;
      commandPollBusyRef.current = true;
      try {
        const panelId = panelIdRef.current;
        const command = await api<UserTabCommand | null>(apiBaseUrl,
          `/api/browser/user-tabs/panel/${encodeURIComponent(panelId)}/commands/next`);
        if (!command) return;
        if (locallyReleasedTabIdsRef.current.has(command.tab_id)) {
          await api(apiBaseUrl, `/api/browser/user-tabs/commands/${encodeURIComponent(command.command_id)}/result`, {
            method: 'POST', json: { success: false, error: 'User reclaimed browser tab' },
          }).catch(() => undefined);
          return;
        }
        const prefix = `${panelId}:`;
        const localId = command.tab_id.startsWith(prefix) ? Number(command.tab_id.slice(prefix.length)) : NaN;
        const view = Number.isInteger(localId) ? viewRefs.current.get(localId) : undefined;
        if (!view || !readyWebviewsRef.current.has(localId)) {
          await api(apiBaseUrl, `/api/browser/user-tabs/commands/${encodeURIComponent(command.command_id)}/result`, {
            method: 'POST', json: { success: false, error: 'Claimed tab is no longer available' },
          }).catch(() => undefined);
          return;
        }
        activeUserCommandRef.current = { tab_id: command.tab_id, command_id: command.command_id };
        try {
          const result = await executeUserTabCommand(view, command, userTabElementRefs.current);
          if (locallyReleasedTabIdsRef.current.has(command.tab_id)) throw new Error('User reclaimed browser tab');
          await api(apiBaseUrl, `/api/browser/user-tabs/commands/${encodeURIComponent(command.command_id)}/result`, {
            method: 'POST', json: { success: result.success !== false, result, error: typeof result.error === 'string' ? result.error : '' },
          });
        } catch (error) {
          await api(apiBaseUrl, `/api/browser/user-tabs/commands/${encodeURIComponent(command.command_id)}/result`, {
            method: 'POST', json: { success: false, error: String(error).slice(0, 2000) },
          }).catch(() => undefined);
        } finally {
          if (activeUserCommandRef.current?.command_id === command.command_id) activeUserCommandRef.current = null;
        }
      } catch { /* backend startup or transient loopback failure */ }
      finally {
        commandPollBusyRef.current = false;
        if (!stopped) timer = window.setTimeout(() => { void poll(); }, 250);
      }
    };
    void poll();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [apiBaseUrl]);

  useEffect(() => {
    if (!apiBaseUrl) return;
    const payload = tabs.map((tab) => ({ panel_id: panelIdRef.current, tab_id: String(tab.id), url: tab.url, title: tab.title }));
    void api(apiBaseUrl, '/api/browser/user-tabs', { method: 'PUT', json: payload }).catch(() => undefined);
  }, [apiBaseUrl, tabs]);

  useEffect(() => {
    if (!apiBaseUrl) return;
    const panelId = panelIdRef.current;
    return () => { void api(apiBaseUrl, `/api/browser/user-tabs/panel/${encodeURIComponent(panelId)}`, { method: 'DELETE' }).catch(() => undefined); };
  }, [apiBaseUrl]);

  useEffect(() => {
    let cancelled = false;
    if (!activeOrigin) { setSiteGrants({}); return; }
    const bridge = window.atlasBrowserDesktop;
    if (!bridge) { setSiteGrants({}); return; }
    void bridge.getSitePermissions(activeOrigin).then((result) => {
      if (!cancelled && result.origin === activeOrigin) setSiteGrants(result.permissions ?? {});
    }).catch(() => { if (!cancelled) setSiteGrants({}); });
    return () => { cancelled = true; };
  }, [activeOrigin]);

  const go = (event?: FormEvent) => {
    event?.preventDefault();
    if (activeTab) navigateTabRef.current(activeTab.id, activeTab.address);
  };
  const activateTab = (id: number) => {
    const tab = tabsRef.current.find((item) => item.id === id);
    if (!tab) return;
    if (designOpen) closeDesignInspector();
    activeTabIdRef.current = id;
    setActiveTabId(id);
    const lastActivatedAt = Date.now();
    tabsRef.current = tabsRef.current.map((item) => item.id === id ? { ...item, lastActivatedAt } : item);
    setTabs(tabsRef.current);
    setPendingPick(null);
    setAnnotation('');
    const view = viewRefs.current.get(id);
    setNav(safeNavigation(view));
    reportUrlRef.current(tab.url);
  };
  const addTab = () => {
    if (tabsRef.current.length >= MAX_BROWSER_TABS) {
      onToastRef.current(t("最多 32 个浏览器标签；请先关闭一个"));
      return;
    }
    const id = nextTabIdRef.current++;
    const tab: BrowserTab = { id, initialUrl: '', url: '', address: '', title: t("新标签页"), zoom: 1, lastActivatedAt: Date.now() };
    const next = [...tabsRef.current, tab];
    tabsRef.current = next;
    activeTabIdRef.current = id;
    setTabs(next);
    setActiveTabId(id);
    setNav({ back: false, forward: false });
    setLocalFile(null);
    setPendingPick(null);
    setAnnotation('');
    reportUrlRef.current('');
    window.requestAnimationFrame(() => tabButtonRefs.current.get(id)?.focus());
  };
  const closeTab = (id: number) => {
    const current = tabsRef.current;
    const index = current.findIndex((tab) => tab.id === id);
    if (index < 0) return;
    const hostId = hostTabIdRef.current.get(id);
    if (hostModeRef.current && hostId) {
      void hostBridgeRef.current?.close(hostId).catch(() => undefined);
    }
    hostTabIdRef.current.delete(id);
    hostTabsRef.current.delete(id);
    hostViewProxiesRef.current.delete(id);
    if (hostId) hostLocalIdRef.current.delete(hostId);
    if (id === activeTabIdRef.current && signalsOnRef.current) stopPageSignals();
    viewRefs.current.get(id)?.setZoomFactor(1);
    if (zoomBannerTimerRef.current !== null) window.clearTimeout(zoomBannerTimerRef.current);
    setZoomBannerTab((currentId) => currentId === id ? null : currentId);
    const closingActive = id === activeTabIdRef.current;
    let next = current.filter((tab) => tab.id !== id);
    if (!next.length) {
      const blankId = nextTabIdRef.current++;
      next = [{ id: blankId, initialUrl: '', url: '', address: '', title: t("新标签页"), zoom: 1, lastActivatedAt: Date.now() }];
    }
    tabsRef.current = next;
    setTabs(next);
    viewRefs.current.delete(id);
    webviewRefCallbacks.current.delete(id);
    tabButtonRefCallbacks.current.delete(id);
    setLoadingTabs((previous) => { const loading = new Set(previous); loading.delete(id); return loading; });
    const target = next[Math.min(index, next.length - 1)];
    if (closingActive) {
      const lastActivatedAt = Date.now();
      next = next.map((tab) => tab.id === target.id ? { ...tab, lastActivatedAt } : tab);
      tabsRef.current = next;
      setTabs(next);
      activeTabIdRef.current = target.id;
      setActiveTabId(target.id);
      setPendingPick(null);
      setAnnotation('');
      const view = viewRefs.current.get(target.id);
      setNav(safeNavigation(view));
      reportUrlRef.current(target.url);
      window.requestAnimationFrame(() => tabButtonRefs.current.get(target.id)?.focus());
    }
  };
  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 't') {
      event.preventDefault(); addTab(); return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'w') {
      event.preventDefault(); closeTab(activeTabIdRef.current); return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'l') {
      event.preventDefault(); addressInputRef.current?.focus(); addressInputRef.current?.select(); return;
    }
    const destination = event.key === 'ArrowRight' ? (index + 1) % tabs.length
      : event.key === 'ArrowLeft' ? (index - 1 + tabs.length) % tabs.length
        : event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : -1;
    if (destination >= 0 && tabs[destination]) {
      event.preventDefault();
      const next = tabs[destination];
      activateTab(next.id);
      tabButtonRefs.current.get(next.id)?.focus();
    }
  };
  const pick = async (kind: 'element' | 'region') => {
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!view || picking) return;
    setPicking(kind);
    try {
      const result = await view.executeJavaScript<{ selector?: string; xpath?: string; tag?: string; text: string; html?: string; pageTitle?: string; role?: string; accessibleName?: string; attributes?: Record<string, string>; computedStyle?: Record<string, string>; contextText?: string; rect: Rect; viewport: number } | null>(kind === 'element' ? PICKER : REGION);
      if (!result) return;
      let screenshot: string | undefined;
      try { screenshot = await cropElement((await view.capturePage()).toDataURL(), result.rect, result.viewport); } catch { screenshot = undefined; }
      setPendingPick({ kind, url: view.getURL(), selector: result.selector ?? '', xpath: result.xpath, tag: result.tag ?? '', text: result.text, html: result.html ?? '',
        pageTitle: result.pageTitle, role: result.role, accessibleName: result.accessibleName, attributes: result.attributes,
        computedStyle: result.computedStyle, contextText: result.contextText, viewportRect: result.rect, screenshot });
      setAnnotation('');
    } catch {
      onToast(kind === 'element' ? t("这个页面不允许点选元素") : t("这个页面不允许框选"));
    } finally { setPicking(''); }
  };

  const openDesignInspector = async () => {
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!view || !readyWebviewsRef.current.has(activeTabIdRef.current)) return;
    try {
      const found = await view.executeJavaScript<Array<{ name: string; value: string }>>(READ_ROOT_TOKENS);
      const tokens = found.map(({ name, value }) => ({ name, value, category: classifyDesignToken(name, value) }));
      designBaseTokensRef.current = tokens;
      inspectSessionRef.current += 1;
      setDesignTokens(tokens);
      setDesignPatches([]);
      setDesignInspection(null);
      setInspectError('');
      setApplyPlan(null);
      setPendingEdits([]);
      setApplyError('');
      setApplyStatus('');
      setSignalTimeline([]);
      setSignalSummary(null);
      setSignalError('');
      setDesignOpen(true);
    } catch { onToast(t("无法读取当前页面的 :root CSS 变量")); }
  };
  const changeDesignToken = (name: string, value: string) => {
    const base = designBaseTokensRef.current;
    const patch = createDesignPatch(base, name, value);
    if (!patch) {
      const original = base.find((token) => token.name === name);
      if (original && original.value === value.trim()) {
        setDesignPatches((current) => current.filter((item) => item.property !== name));
        setDesignTokens((current) => current.map((token) => token.name === name ? original : token));
        void viewRefs.current.get(activeTabIdRef.current)?.executeJavaScript(WRITE_ROOT_TOKEN(name, original.value)).catch(() => undefined);
      }
      return;
    }
    setDesignPatches((current) => [...current.filter((item) => item.property !== name), patch]);
    setDesignTokens((current) => applyDesignPatch(current, patch));
    void viewRefs.current.get(activeTabIdRef.current)?.executeJavaScript(WRITE_ROOT_TOKEN(name, patch.after)).catch(() => onToast(t("实时预览变量失败")));
  };
  const clearDesignInspection = () => {
    inspectSessionRef.current += 1;
    setDesignInspection(null);
    setInspectError('');
    setInspectLoading(false);
    for (const view of viewRefs.current.values()) void view.executeJavaScript(ELEMENT_INSPECTOR_CLEANUP).catch(() => undefined);
  };
  const inspectDesignElement = async () => {
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!view || !readyWebviewsRef.current.has(activeTabIdRef.current)) return;
    if (!apiBaseUrl || !workspace) {
      setInspectError('需要先打开一个工作区，才能把元素映射到项目 token 和源文件。');
      return;
    }
    const session = inspectSessionRef.current + 1;
    inspectSessionRef.current = session;
    setInspectLoading(true);
    setInspectError('');
    try {
      const raw = await view.executeJavaScript<unknown>(ELEMENT_INSPECTOR_SCRIPT);
      if (session !== inspectSessionRef.current || !raw) return;
      const element = normalizeInspectedElement(raw);
      if (!element) { setInspectError('无法读取这个元素的信息。'); return; }
      const response = await api<unknown>(apiBaseUrl, '/api/forge/design/inspect', {
        method: 'POST',
        json: createInspectRequestBody(element, workspace),
      });
      if (session !== inspectSessionRef.current) return;
      setDesignInspection(toDesignInspection(response, workspace));
    } catch (error) {
      if (session !== inspectSessionRef.current) return;
      const message = error instanceof Error ? error.message : String(error);
      setInspectError(`元素检查失败：${message}`);
    } finally {
      if (session === inspectSessionRef.current) setInspectLoading(false);
    }
  };
  const flushPageSignals = async (drainScript = PAGE_SIGNALS_DRAIN) => {
    if (!apiBaseUrl || signalBusyRef.current) return;
    const session = signalSessionRef.current;
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!session || !view) return;
    signalBusyRef.current = true;
    try {
      const raw = await view.executeJavaScript<unknown>(drainScript);
      const batch = normalizeSignalBatch(raw, session);
      if (!batch.events.length) return;
      const response = await api<{ summary?: unknown }>(apiBaseUrl, '/api/forge/design/signals', {
        method: 'POST',
        json: createSignalsRequestBody(batch),
      });
      const summary = toPageSignalSummary(response?.summary);
      if (summary) setSignalSummary(summary);
      setSignalTimeline((current) => [...current, ...batch.events].slice(-200));
    } catch (error) {
      setSignalError(`页面信号采集失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      signalBusyRef.current = false;
    }
  };
  const startPageSignals = async () => {
    const view = viewRefs.current.get(activeTabIdRef.current);
    if (!view || !readyWebviewsRef.current.has(activeTabIdRef.current)) { setSignalError('当前页面还不能采集信号。'); return; }
    if (!apiBaseUrl) { setSignalError('需要后端地址才能保存页面信号。'); return; }
    try {
      await view.executeJavaScript(PAGE_SIGNALS_SCRIPT);
      if (signalTimerRef.current !== null) window.clearInterval(signalTimerRef.current);
      const session = createSignalSessionId();
      signalSessionRef.current = session;
      signalsOnRef.current = true;
      setSignalsOn(true);
      setSignalError('');
      setSignalTimeline([]);
      setSignalSummary(null);
      signalTimerRef.current = window.setInterval(() => { void flushPageSignals(); }, 2000);
    } catch {
      setSignalError('这个页面不允许注入页面信号脚本。');
    }
  };
  const stopPageSignals = (options: { clearRemote?: boolean } = {}) => {
    if (signalTimerRef.current !== null) { window.clearInterval(signalTimerRef.current); signalTimerRef.current = null; }
    const session = signalSessionRef.current;
    const view = viewRefs.current.get(activeTabIdRef.current);
    signalSessionRef.current = '';
    signalsOnRef.current = false;
    setSignalsOn(false);
    if (!view) return;
    void view.executeJavaScript<unknown>(PAGE_SIGNALS_STOP).then(async (raw) => {
      if (!apiBaseUrl || !session) return;
      const batch = normalizeSignalBatch(raw, session);
      if (batch.events.length) {
        try {
          const response = await api<{ summary?: unknown }>(apiBaseUrl, '/api/forge/design/signals', {
            method: 'POST',
            json: createSignalsRequestBody(batch),
          });
          const summary = toPageSignalSummary(response?.summary);
          if (summary) setSignalSummary(summary);
          setSignalTimeline((current) => [...current, ...batch.events].slice(-200));
        } catch { /* the backend may already be gone on shutdown */ }
      }
      if (options.clearRemote !== false) {
        try { await api(apiBaseUrl, `/api/forge/design/signals/${encodeURIComponent(session)}`, { method: 'DELETE' }); } catch { /* cleanup is best-effort */ }
      }
    }).catch(() => undefined);
  };
  const clearPageSignals = () => {
    const session = signalSessionRef.current;
    setSignalTimeline([]);
    setSignalSummary(null);
    setSignalError('');
    if (session && apiBaseUrl) {
      void api(apiBaseUrl, `/api/forge/design/signals/${encodeURIComponent(session)}`, { method: 'DELETE' }).catch(() => undefined);
    }
  };
  const togglePageSignals = () => { if (signalsOnRef.current) stopPageSignals(); else void startPageSignals(); };
  const resetApplyState = () => {
    setApplyPlan(null);
    setPendingEdits([]);
    setApplyError('');
  };
  const requestApplyPlan = async (edits: DesignEdit[]) => {
    if (!apiBaseUrl || !workspace) { setApplyError('需要先打开一个工作区，才能写回项目样式。'); return; }
    if (!edits.length) { setApplyError('没有可应用的样式表目标：请先检查元素并在 CSS 行上应用建议。'); return; }
    setApplying(true);
    setApplyError('');
    setApplyStatus('');
    try {
      const raw = await api<unknown>(apiBaseUrl, '/api/forge/design/apply', {
        method: 'POST',
        json: createApplyRequestBody(workspace, edits, { dryRun: true }),
      });
      const plan = toDesignApplyPlan(raw, workspace);
      setPendingEdits(edits);
      setApplyPlan(plan);
      setApplyStatus(plan.changed
        ? `dry run：${plan.files.filter((file) => file.changed).length} 个文件待确认，尚未写入`
        : 'dry run：没有需要写入的差异');
    } catch (error) {
      setApplyError(`生成补丁失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setApplying(false);
    }
  };
  const applySuggestion = (suggestion: DesignSuggestion, candidate: SourceCandidate) => {
    const edit = createDesignEdit(suggestion, candidate);
    if (!edit) { setApplyError('这条建议没有可写入的 CSS 声明目标。'); return; }
    void requestApplyPlan([edit]);
  };
  const applyAllSuggestions = () => {
    const edits = buildDesignEdits(designInspection?.suggestions ?? [], designInspection?.sourceCandidates ?? []);
    void requestApplyPlan(edits);
  };
  const confirmApply = async () => {
    if (!apiBaseUrl || !workspace || !applyPlan || !pendingEdits.length) return;
    setApplying(true);
    setApplyError('');
    try {
      const raw = await api<unknown>(apiBaseUrl, '/api/forge/design/apply', {
        method: 'POST',
        json: createConfirmRequestBody(workspace, pendingEdits, applyPlan),
      });
      const transaction = toDesignTransaction(raw);
      setLastTransaction(transaction.transactionId);
      setApplyPlan(null);
      setPendingEdits([]);
      setApplyStatus(`已应用 ${transaction.filesWritten.length} 个文件；可回滚`);
      onToast(t(`已写回 ${transaction.filesWritten.join('、')}`));
    } catch (error) {
      setApplyError(`应用失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setApplying(false);
    }
  };
  const cancelApply = () => {
    resetApplyState();
    setApplyStatus('已取消，未写入任何文件');
  };
  const rollbackApply = async () => {
    if (!apiBaseUrl || !workspace || !lastTransaction) return;
    setApplying(true);
    setApplyError('');
    try {
      const raw = await api<unknown>(apiBaseUrl, '/api/forge/design/rollback', {
        method: 'POST',
        json: createRollbackRequestBody(workspace, lastTransaction),
      });
      const result = toDesignRollbackResult(raw, lastTransaction);
      setLastTransaction('');
      setApplyStatus(`已回滚 ${result.restored.length} 个文件`);
      onToast(result.restored.length ? t(`已回滚 ${result.restored.join('、')}`) : t("没有需要回滚的文件"));
    } catch (error) {
      setApplyError(`回滚失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setApplying(false);
    }
  };
  const closeDesignInspector = () => {
    stopPageSignals();
    resetApplyState();
    setApplyStatus('');
    setLastTransaction('');
    void viewRefs.current.get(activeTabIdRef.current)?.executeJavaScript(CLEAR_ROOT_PREVIEW).catch(() => undefined);
    clearDesignInspection();
    setDesignOpen(false);
    setDesignTokens([]);
    setDesignPatches([]);
    designBaseTokensRef.current = [];
  };
  const exportDesignPatches = () => {
    const payload = serializeDesignPatches(designPatches, activeTab?.url ?? '');
    const href = URL.createObjectURL(new Blob([payload], { type: 'application/json' }));
    const anchor = document.createElement('a'); anchor.href = href; anchor.download = 'atlas-design-patches.json'; anchor.click();
    URL.revokeObjectURL(href);
  };
  const sendDesignPatches = () => {
    if (!onAsk || !designPatches.length) return;
    onAsk(`请根据以下 Browser Design :root CSS 变量补丁清单更新当前项目源码。请先确认目标文件及原变量，再只修改对应变量；这里的变更是浏览器临时预览，不代表源码已写回。\n\n${serializeDesignPatches(designPatches, activeTab?.url ?? '')}`);
  };

  if (!desktop) return <Empty title={t("在桌面版里使用")} body={t("浏览器面板需要 Atlas 桌面应用，网页版里不可用。")} icon={<Globe size={22} />} />;

  const size = device === 'fit' ? null : DEVICES[device];
  const scale = size && stage.width && stage.height ? Math.min(1, stage.width / size.width, stage.height / size.height) : 1;
  const button = 'grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-35 disabled:hover:bg-transparent';
  const finishPick = () => {
    if (!pendingPick) return;
    const note = annotation.trim();
    onPick(note ? { ...pendingPick, text: t(`${pendingPick.text}${pendingPick.text ? '\n\n' : ''}用户批注：${note}`) } : pendingPick);
    setPendingPick(null);
    setAnnotation('');
  };
  const localKind = localFile ? localDocumentKind(localFile) : null;
  const activeView = activeTab ? viewRefs.current.get(activeTab.id) : undefined;
  const activeLoadError = activeTab ? loadErrors[activeTab.id] : undefined;
  const loading = loadingTabs.has(activeTabId);
  useEffect(() => {
    const view = viewRefs.current.get(activeTabId);
    if (view && activeTab && readyWebviewsRef.current.has(activeTabId)) { try { view.setZoomFactor(activeTab.zoom); } catch { /* guest teardown */ } }
  }, [activeTabId, activeTab?.zoom, hostRevision]);
  const updateZoom = (id: number, next: number) => {
    const factor = Math.max(0.5, Math.min(2, Math.round(next * 100) / 100));
    setTabs((previous) => previous.map((tab) => tab.id === id ? { ...tab, zoom: factor } : tab));
    tabsRef.current = tabsRef.current.map((tab) => tab.id === id ? { ...tab, zoom: factor } : tab);
    if (readyWebviewsRef.current.has(id)) { try { viewRefs.current.get(id)?.setZoomFactor(factor); } catch { /* guest teardown */ } }
    setZoomBannerTab(id);
    if (zoomBannerTimerRef.current !== null) window.clearTimeout(zoomBannerTimerRef.current);
    zoomBannerTimerRef.current = window.setTimeout(() => setZoomBannerTab((current) => current === id ? null : current), 2200);
  };
  useEffect(() => {
    const unsubscribe = window.atlasDesktop?.onBrowserZoom?.(({ webContentsId, action, factor: actualFactor }) => {
      const entry = [...viewRefs.current.entries()].find(([, view]) => {
        try { return view.getWebContentsId() === webContentsId; } catch { return false; }
      });
      if (!entry) return;
      const current = tabsRef.current.find((tab) => tab.id === entry[0])?.zoom ?? 1;
      const factor = action === 'sync' ? Number(actualFactor) : action === 'in' ? current + 0.1 : action === 'out' ? current - 0.1 : 1;
      updateZoom(entry[0], Number.isFinite(factor) ? factor : current);
    });
    return () => unsubscribe?.();
  }, [activeTabId, activeTab?.zoom]);
  zoomGestureRef.current = (id, event) => {
    if (event.defaultPrevented) return;
    if (event instanceof WheelEvent && event.ctrlKey) {
      event.preventDefault();
      const current = tabsRef.current.find((tab) => tab.id === id)?.zoom ?? 1;
      updateZoom(id, current + (event.deltaY < 0 ? 0.1 : -0.1));
      return;
    }
    if (!(event instanceof KeyboardEvent) || !(event.ctrlKey || event.metaKey)) return;
    const key = event.key.toLowerCase();
    const current = tabsRef.current.find((tab) => tab.id === id)?.zoom ?? 1;
    if (key === '+' || key === '=' || key === 'add') updateZoom(id, current + 0.1);
    else if (key === '-' || key === '_' || key === 'subtract') updateZoom(id, current - 0.1);
    else if (key === '0') updateZoom(id, 1);
    else return;
    event.preventDefault();
  };
  useEffect(() => {
    const view = readyWebviewsRef.current.has(activeTabId) ? viewRefs.current.get(activeTabId) : undefined;
    if (view && activeTab && readyWebviewsRef.current.has(activeTabId)) { try { view.setZoomFactor(activeTab.zoom); } catch { /* guest teardown */ } }
  }, [activeTabId, activeTab?.zoom, hostRevision]);
  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey) || !activeTab) return;
      const key = event.key.toLowerCase();
      if (key === 'l') {
        event.preventDefault(); event.stopPropagation();
        addressInputRef.current?.focus(); addressInputRef.current?.select(); return;
      }
      if (key === '+' || key === '=' || key === 'add') {
        event.preventDefault(); updateZoom(activeTabIdRef.current, (tabsRef.current.find((tab) => tab.id === activeTabIdRef.current)?.zoom ?? 1) + 0.1);
      } else if (key === '-' || key === '_' || key === 'subtract') {
        event.preventDefault(); updateZoom(activeTabIdRef.current, (tabsRef.current.find((tab) => tab.id === activeTabIdRef.current)?.zoom ?? 1) - 0.1);
      } else if (key === '0') {
        event.preventDefault(); updateZoom(activeTabIdRef.current, 1);
      }
    };
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey || !activeTab) return;
      if (event.target instanceof Element && event.target.closest('webview')) return;
      event.preventDefault();
      const current = tabsRef.current.find((tab) => tab.id === activeTabIdRef.current)?.zoom ?? 1;
      updateZoom(activeTabIdRef.current, current + (event.deltaY < 0 ? 0.1 : -0.1));
    };
    document.addEventListener('keydown', onKey, true);
    const stage = stageRef.current;
    stage?.addEventListener('wheel', onWheel, { passive: false });
    return () => {
      document.removeEventListener('keydown', onKey, true);
      stage?.removeEventListener('wheel', onWheel);
      if (zoomBannerTimerRef.current !== null) window.clearTimeout(zoomBannerTimerRef.current);
    };
  }, [activeTabId, activeTab?.id]);
  useEffect(() => {
    const view = viewRefs.current.get(activeTabId);
    let contentsId: number | null = null;
    try { contentsId = view?.getWebContentsId() ?? null; } catch { contentsId = null; }
    window.atlasDesktop?.setBrowserAddressShortcutWebContents?.(contentsId);
    const unsubscribe = window.atlasDesktop?.onBrowserAddressShortcut?.(() => {
      addressInputRef.current?.focus(); addressInputRef.current?.select();
    });
    return () => { unsubscribe?.(); window.atlasDesktop?.setBrowserAddressShortcutWebContents?.(null); };
  }, [activeTabId, activeTab?.id, hostRevision]);
  const hasActiveOriginPermissions = Boolean(activeOrigin && sitePermissions?.origin === activeOrigin);
  return <div className="flex h-full min-h-0 flex-col gap-2">
    <div className="flex min-w-0 items-center gap-1 border-b border-line" aria-label={t("浏览器标签")}>
      <div role="tablist" aria-label={t("浏览器标签页")} className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto py-1">
        {tabs.map((tab, index) => {
          const selected = tab.id === activeTabId;
          return <div key={tab.id} role="presentation" className={cn('flex h-7 max-w-52 shrink-0 items-center rounded-lg', selected ? 'bg-selected text-fg' : 'text-fg-3 hover:bg-hover')}>
            <button ref={getTabButtonRef(tab.id)} type="button" role="tab" id={`browser-tab-${tab.id}`} aria-selected={selected} aria-controls="browser-tabpanel" tabIndex={selected ? 0 : -1}
              aria-label={`${tab.title}${tab.url ? `，${tab.url}` : ''}${tab.initialUrl && !liveTabIds.has(tab.id) ? '，已休眠，切换时恢复' : ''}`} title={`${tab.url || tab.title}${tab.initialUrl && !liveTabIds.has(tab.id) ? ' · 已休眠，切换时恢复' : ''}`} onClick={() => activateTab(tab.id)} onKeyDown={(event) => onTabKeyDown(event, index)}
              className="h-full min-w-0 truncate rounded-l-lg px-2 text-left text-[11.5px] outline-none focus-visible:ring-2 focus-visible:ring-brand">
              {loadingTabs.has(tab.id) && <span aria-label={t("正在加载")} className="mr-1 inline-block size-1.5 animate-pulse rounded-full bg-brand align-middle" />}
              {tab.initialUrl && !liveTabIds.has(tab.id) && <span aria-hidden="true" className="mr-1 text-fg-3">◌</span>}{tab.title}
            </button>
            <button type="button" aria-label={t(`关闭标签：${tab.title}`)} title={t("关闭标签")} onClick={() => closeTab(tab.id)} onKeyDown={(event) => onTabKeyDown(event, index)}
              className="grid size-6 shrink-0 place-items-center rounded-r-lg text-fg-3 hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"><X size={11} /></button>
          </div>;
        })}
      </div>
      <button type="button" aria-label={t("新建浏览器标签")} title={t("新建标签（Ctrl/⌘+T）")} onClick={addTab} onKeyDown={(event) => onTabKeyDown(event, tabs.length - 1)}
        className="grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"><Plus size={14} /></button>
    </div>
    <div role="status" aria-label={t("标签接管状态")} className={cn('flex shrink-0 items-center gap-2 rounded-lg px-2.5 py-1 text-[10.5px]', claimedTabs[activeTabId] ? 'bg-brand-soft text-fg' : 'bg-sunken text-fg-3')}>
      <span className="min-w-0 flex-1">{claimedTabs[activeTabId] ? t("Agent 已接管此标签。你可以随时收回控制权。") : t("当前标签由你控制 · Agent 尚未接管此标签")}</span>
      {claimedTabs[activeTabId] && <button type="button" onClick={() => {
        const id = `${panelIdRef.current}:${activeTabId}`;
        locallyReleasedTabIdsRef.current.add(id);
        setClaimedTabs((previous) => ({ ...previous, [activeTabId]: false }));
        if (activeUserCommandRef.current?.tab_id === id) viewRefs.current.get(activeTabId)?.stop();
        if (!apiBaseUrl) return;
        void api(apiBaseUrl, `/api/browser/user-tabs/${encodeURIComponent(id)}/release`, { method: 'POST' })
          .then(() => setClaimedTabs((previous) => ({ ...previous, [activeTabId]: false })))
          .catch((error) => {
            locallyReleasedTabIdsRef.current.delete(id);
            setClaimedTabs((previous) => ({ ...previous, [activeTabId]: true }));
            onToast(t(`无法收回标签控制权：${String(error)}`));
          });
      }} className="shrink-0 rounded-md bg-surface px-2 py-1 text-fg hover:bg-hover">{t("收回控制权")}</button>}
    </div>
    <form onSubmit={go} className="flex items-center gap-1">
      <button type="button" aria-label={t("后退")} disabled={!nav.back || Boolean(localFile)} onClick={() => activeView?.goBack()} className={button}><ArrowLeft size={15} /></button>
      <button type="button" aria-label={t("前进")} disabled={!nav.forward || Boolean(localFile)} onClick={() => activeView?.goForward()} className={button}><ArrowRight size={15} /></button>
      <button type="button" aria-label={loading ? '停止加载' : '刷新'} disabled={!activeTab?.url || Boolean(localFile)} onClick={() => loading ? activeView?.stop() : activeView?.reload()} className={button}>{loading ? <X size={15} /> : <RotateCw size={14} />}</button>
      <input ref={addressInputRef} aria-keyshortcuts="Control+L Meta+L" title={t("聚焦并全选地址（Ctrl+L / ⌘+L；浏览器面板内覆盖页面快捷键）")} value={activeTab?.address ?? ''} onChange={(event) => {
        const value = event.target.value;
        if (activeTab) setTabs((previous) => previous.map((tab) => tab.id === activeTab.id ? { ...tab, address: value } : tab));
      }} onFocus={(event) => event.target.select()} placeholder={t("输入网址、localhost:端口，或搜索")} aria-label={t("地址")}
        className="h-8 min-w-0 flex-1 rounded-[9px] bg-sunken px-3 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      <input ref={localFileInput} type="file" accept=".html,.htm,.pdf,image/*,video/*" className="hidden" aria-label={t("选择本地 HTML、PDF、图片或视频")} onChange={(event) => {
        const file = event.currentTarget.files?.[0];
        event.currentTarget.value = '';
        if (!file) return;
        if (!localDocumentKind(file)) {
          onToast(t("请选择 HTML、PDF、图片或视频文件")); return;
        }
        setLocalFile(file);
      }} />
      <button type="button" aria-label={t("预览本地文档")} title={t("预览本地 HTML、PDF、图片或视频")} onClick={() => localFileInput.current?.click()} className={button}><FileText size={15} /></button>
      <button type="button" aria-label={t("点选页面元素发给 Atlas")} title={t("点选页面元素并添加批注（Esc 取消）")} disabled={!activeTab?.url || Boolean(picking) || Boolean(localFile)} onClick={() => void pick('element')}
        className={cn(button, picking === 'element' && '!bg-brand-soft !text-fg')}><Crosshair size={15} /></button>
      <button type="button" aria-label={t("框选页面区域发给 Atlas")} title={t("框选一块区域并添加批注（Esc 取消）")} disabled={!activeTab?.url || Boolean(picking) || Boolean(localFile)} onClick={() => void pick('region')}
        className={cn(button, picking === 'region' && '!bg-brand-soft !text-fg')}><BoxSelect size={15} /></button>
      <button type="button" aria-label={t("打开 Design 样式检查器")} title={t("编辑页面 :root CSS 变量并检查页面元素（只读建议）")} aria-pressed={designOpen} disabled={!activeTab?.url || Boolean(localFile)} onClick={() => designOpen ? closeDesignInspector() : void openDesignInspector()}
        className={cn(button, designOpen && '!bg-brand-soft !text-fg')}><Paintbrush size={14} /></button>
      {onAsk && <button type="button" aria-label={t("让 Atlas 总结这页")} title={t("让 Atlas 读这页正文（视频读字幕）并总结要点")} disabled={!activeTab?.url || Boolean(localFile) || /^(about|file|data):/i.test(activeTab?.url ?? '')}
        onClick={() => {
          const current = activeView?.getURL() || activeTab?.url || '';
          const local = /^https?:\/\/(localhost|127\.0\.0\.1)(:|\/|$)/i.test(current);
          onAsk(`用 web_extract 读取这个${/youtube\.com|youtu\.be|bilibili\.com/i.test(current) ? '视频的字幕' : '网页的正文'}${local ? '（是我本机的开发页面，allow_local 设为 true）' : ''}，然后用中文总结要点，最后列出值得注意的细节：
${current}`);
        }} className={button}><ScrollText size={15} /></button>}
      <button type="button" aria-label={t("开发者工具")} disabled={!activeTab?.url || Boolean(localFile)} onClick={() => activeView?.openDevTools()} className={button}><Code2 size={15} /></button>
    </form>
    {findOpen && <div className="flex items-center gap-1 rounded-lg border border-line bg-surface px-2 py-1" role="search" aria-label={t("页内查找")}>
      <input ref={findInputRef} value={findText} onChange={(event) => searchPage(event.target.value)} onKeyDown={(event) => {
        if (isSubmitEnter(event)) { event.preventDefault(); searchPage(findText, !event.shiftKey, true); }
      }} placeholder={t("查找当前页面")} aria-label={t("查找文本")} className="h-7 min-w-0 flex-1 bg-transparent text-[12px] outline-none" />
      <span className="min-w-12 text-center text-[11px] text-fg-3" aria-live="polite">{findText ? `${findCount.matches ? findCount.activeMatchOrdinal : 0}/${findCount.matches}` : '0/0'}</span>
      <button type="button" aria-label={t("上一个匹配")} title={t("上一个匹配")} disabled={!findCount.matches} onClick={() => searchPage(findText, false, true)} className={button}><ArrowLeft size={14} /></button>
      <button type="button" aria-label={t("下一个匹配")} title={t("下一个匹配")} disabled={!findCount.matches} onClick={() => searchPage(findText, true, true)} className={button}><ArrowRight size={14} /></button>
      <button type="button" aria-label={t("关闭查找")} title={t("关闭（Esc）")} onClick={closeFind} className={button}><X size={14} /></button>
    </div>}
    {activeTab?.url && !localFile && !hostMode && <div className="flex items-center gap-0.5 text-[12px]" role="group" aria-label={t("预览尺寸")}>
      {(Object.keys(DEVICES) as Device[]).map((key) => {
        const Icon = DEVICES[key].icon;
        return <button key={key} type="button" onClick={() => setDevice(key)} aria-pressed={device === key}
          className={cn('inline-flex h-6 items-center gap-1 rounded-md px-2', device === key ? 'bg-selected text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}>
          <Icon size={12} />{DEVICES[key].label}</button>;
      })}
      {size && <span className="ml-auto tabular-nums text-fg-3">{size.width} × {size.height}{scale < 1 ? ` · ${Math.round(scale * 100)}%` : ''}</span>}
    </div>}
    {activeTab?.url && /^https?:/i.test(activeTab.url) && !localFile && <details className="shrink-0 rounded-lg border border-line bg-panel px-2.5 py-1.5 text-[11.5px] text-fg-2">
      <summary className="cursor-pointer select-none">{t(`站点权限 · ${hasActiveOriginPermissions ? '已读取' : '读取中'}`)}</summary>
      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1">
        {['notifications', 'geolocation', 'clipboard-read', 'clipboard-write', 'media'].map((name) => {
          const labels: Record<string, string> = { notifications: '通知', geolocation: '定位', 'clipboard-read': '读取剪贴板', 'clipboard-write': '写入剪贴板', media: '麦克风与摄像头' };
          const state = siteGrants[name] ? t("已允许") : t("默认拒绝");
          return <span key={name} className="inline-flex items-center gap-1.5">{labels[name]}：{state}
            <button type="button" onClick={() => {
              if (!activeOrigin || !window.atlasBrowserDesktop) return;
              const enabled = !siteGrants[name];
              void window.atlasBrowserDesktop.setSitePermission(activeOrigin, name, enabled).then((result) => {
                if (result.ok) setSiteGrants(result.permissions ?? {});
              }).catch((error) => onToast(t(`更新站点权限失败：${String(error)}`)));
            }} className="rounded px-1.5 py-0.5 text-brand hover:bg-hover">{siteGrants[name] ? t("撤销") : t("允许")}</button>
          </span>;
        })}
        <button type="button" onClick={() => {
          const view = viewRefs.current.get(activeTabId);
          if (!view || !readyWebviewsRef.current.has(activeTabId)) return;
          void view.executeJavaScript<{ origin: string; permissions: Record<string, string> }>(SITE_PERMISSION_QUERY)
            .then((result) => { if (result?.origin) setSitePermissions(result); })
            .catch(() => setSitePermissions(null));
        }} className="rounded px-1.5 py-0.5 text-brand hover:bg-hover">{t("重新读取")}</button>
      </div>
      <p className="mb-0 mt-1 text-[10.5px] text-fg-3">{t(`按来源保存授权；未明确允许的权限都会被拒绝。`)}</p>
    </details>}
    {localFile && localFileUrl
      ? <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl bg-white shadow-[inset_0_0_0_1px_var(--line)]" aria-label={t(`本地文档预览：${localFile.name}`)}>
        <div className="flex h-8 shrink-0 items-center gap-2 border-b border-line px-3 text-[12px] text-fg-2">
          <span className="min-w-0 flex-1 truncate">{t(`本地预览 · ${localFile.name}`)}</span>
          <button type="button" aria-label={t("关闭本地文档预览")} onClick={() => setLocalFile(null)} className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={13} /></button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto">
          {localKind === 'image' && <img src={localFileUrl} alt={localFile.name} className="mx-auto max-h-full max-w-full object-contain" />}
          {localKind === 'video' && <video src={localFileUrl} controls className="h-full w-full" aria-label={localFile.name} />}
          {localKind === 'pdf' && <iframe src={localFileUrl} title={t(`PDF 预览：${localFile.name}`)} className="h-full min-h-[360px] w-full border-0" />}
          {localKind === 'html' && <iframe src={localFileUrl} title={t(`HTML 预览：${localFile.name}`)} sandbox="allow-scripts" className="h-full min-h-[360px] w-full border-0" />}
        </div>
      </section>
      : null}
    <div ref={stageRef} role="tabpanel" id="browser-tabpanel" aria-labelledby={`browser-tab-${activeTabId}`} tabIndex={0} className={cn('relative flex min-h-0 flex-1 outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand', localFile && 'hidden', size && 'items-start justify-center overflow-hidden')}>
      {zoomBannerTab === activeTabId && activeTab?.initialUrl && <div role="group" aria-label={t("网页缩放")} className="absolute right-3 top-3 z-40 flex items-center gap-1 rounded-xl border border-line bg-panel/95 p-1.5 text-fg shadow-xl backdrop-blur">
        <button type="button" aria-label={t("缩小网页")} title={t("缩小网页（Ctrl 加减号）")} onClick={() => updateZoom(activeTabId, activeTab.zoom - 0.1)} className="grid size-7 place-items-center rounded-lg text-fg-2 hover:bg-hover"><span aria-hidden="true">−</span></button>
        <span className="min-w-12 text-center font-mono text-[11px] tabular-nums" aria-live="polite">{Math.round(activeTab.zoom * 100)}%</span>
        <button type="button" aria-label={t("放大网页")} title={t("放大网页（Ctrl 加加号）")} onClick={() => updateZoom(activeTabId, activeTab.zoom + 0.1)} className="grid size-7 place-items-center rounded-lg text-fg-2 hover:bg-hover"><span aria-hidden="true">+</span></button>
        <span aria-hidden="true" className="mx-0.5 h-5 w-px bg-line" />
        <button type="button" aria-label={t("重置网页缩放")} title={t("重置网页缩放（Ctrl+0）")} onClick={() => updateZoom(activeTabId, 1)} className="rounded-lg px-2 py-1 text-[10.5px] text-fg-2 hover:bg-hover">{t(`重置`)}</button>
      </div>}
        {activeLoadError && <section role="alert" aria-label={t("浏览器加载失败指引")} className="absolute inset-x-3 top-3 z-30 max-h-[75%] overflow-auto rounded-xl border border-danger/30 bg-panel p-4 shadow-xl">
          <div className="flex items-start gap-2"><span className="min-w-0 flex-1"><b className="text-[14px] text-danger">{BROWSER_FAILURE_GUIDE[activeLoadError.kind].title}</b><small className="mt-1 block break-all font-mono text-[11px] text-fg-3">{activeLoadError.description} · Chromium {activeLoadError.code}</small></span><button type="button" aria-label={t("关闭错误指引")} onClick={() => setLoadErrors((previous) => { const next = { ...previous }; delete next[activeTabId]; return next; })} className="rounded px-2 text-fg-3 hover:bg-hover">×</button></div>
          <ul className="my-2 grid list-disc gap-1 pl-5 text-[12.5px] text-fg-2">{BROWSER_FAILURE_GUIDE[activeLoadError.kind].checks.map((check) => <li key={check}>{check}</li>)}</ul>
          <div className="flex flex-wrap gap-2"><button type="button" onClick={() => { setLoadErrors((previous) => { const next = { ...previous }; delete next[activeTabId]; return next; }); activeView?.reload(); }} className="rounded-lg bg-brand-soft px-3 py-1.5 text-[12px] text-fg">{t(`重试`)}</button><button type="button" onClick={() => void window.atlasDesktop?.openExternal?.('ms-settings:network-proxy')} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`打开系统代理设置`)}</button></div>
        </section>}
        {/* The page itself is a main-process WebContentsView drawn over this box. */}
        {hostMode && activeTab?.initialUrl && !localFile && <div data-testid="browser-host-placeholder" aria-hidden="true"
          className="pointer-events-none absolute inset-0 rounded-xl bg-white shadow-[inset_0_0_0_1px_var(--line)]" />}
        {/* Other device sizes render at full size and are scaled to fit, so the page lays out as it would there. */}
        {!hostMode && tabs.filter((tab) => tab.initialUrl && liveWebviewTabIds.has(tab.id)).map((tab) => {
          const selected = tab.id === activeTabId;
          return <div key={tab.id} aria-hidden={!selected} className={cn('absolute inset-0 min-h-0 flex', selected ? 'visible' : 'invisible pointer-events-none', size && 'items-start justify-center')}>
            <div style={size ? { width: size.width * scale, height: size.height * scale } : undefined} className={cn(!size && 'flex min-h-0 flex-1', size && 'relative shrink-0')}>
              <webview ref={getWebviewRef(tab.id)} src={tab.url || tab.initialUrl} partition={PARTITION} plugins="true"
            style={size ? { width: size.width, height: size.height, transform: `scale(${scale})`, transformOrigin: 'top left', position: 'absolute', left: 0, top: 0 } : undefined}
            className={cn('overflow-hidden rounded-xl bg-white shadow-[inset_0_0_0_1px_var(--line)]', !size && 'min-h-0 flex-1')} />
            </div>
          </div>;
        })}
        {!activeTab?.initialUrl && <div className="relative z-10 min-h-0 flex-1 overflow-auto">
          <Empty title={t("打开一个页面")} body={t("Agent 起了本地服务，或者你想对照某个网页，都可以在这里看，还能点选元素发给 Atlas。")} icon={<Globe size={22} />} />
          {suggestions.length > 0 && <div className="grid gap-1.5 px-2">
            <p className="m-0 mb-1 text-[12px] text-fg-3">{t(`这次对话里出现的本地地址`)}</p>
            {suggestions.map((item) => <button key={item} type="button" onClick={() => activeTab && navigateTabRef.current(activeTab.id, item)} className="flex items-center gap-2 rounded-xl card-surface px-3 py-2 text-left text-[12.5px] text-fg hover:brightness-105">
              <ExternalLink size={13} className="shrink-0 text-brand" /><span className="truncate font-mono">{item}</span>
            </button>)}
          </div>}
        </div>}
      {/* Floats over the selected page so starting a pick never shifts what the user is about to click. */}
      {picking && !localFile && <p role="status" className="pop pointer-events-none absolute top-2 left-1/2 z-20 m-0 -translate-x-1/2 rounded-lg px-3 py-1.5 text-[12px] whitespace-nowrap text-fg">{t(`${picking === 'element' ? '点一下页面上的元素' : '按住鼠标拖出一块区域'}，按 Esc 取消`)}</p>}
    </div>
    {designOpen && <DesignOverlayToolbar tokens={designTokens} patches={designPatches} onChange={changeDesignToken} onSend={sendDesignPatches} onExport={exportDesignPatches} onClose={closeDesignInspector}
      inspection={designInspection} inspectLoading={inspectLoading} inspectError={inspectError}
      onInspect={() => void inspectDesignElement()} onClearInspection={clearDesignInspection}
      applyPlan={applyPlan} applyError={applyError} applyStatus={applyStatus} applying={applying} canRollback={Boolean(lastTransaction)}
      onApplySuggestion={applySuggestion} onApplyAllSuggestions={applyAllSuggestions} onConfirmApply={() => void confirmApply()}
      onCancelApply={cancelApply} onRollback={() => void rollbackApply()}
      signalsOn={signalsOn} signalSummary={signalSummary} signalTimeline={signalTimeline} signalError={signalError}
      onToggleSignals={togglePageSignals} onClearSignals={clearPageSignals} />}
    {pendingPick && <section aria-label={t("页面批注")} className="shrink-0 rounded-xl border border-line bg-panel p-3 shadow-lg">
      <div className="flex items-start gap-2">
        {pendingPick.screenshot && <img src={pendingPick.screenshot} alt={t("已标记的页面区域")} className="size-14 shrink-0 rounded-lg border border-line object-cover" />}
        <div className="min-w-0 flex-1 text-[12px] text-fg-2">
          <p className="m-0 font-medium">{t(`已标记${pendingPick.kind === 'element' ? '页面元素' : '页面区域'}`)}</p>
          <p className="m-0 mt-1 line-clamp-2 text-fg-3">{pendingPick.kind === 'element' ? `${pendingPick.tag}${pendingPick.role ? ` · ${pendingPick.role}` : ''} · ${pendingPick.selector}` : pendingPick.text || t("区域截图已准备好")}</p>
        </div>
        <button type="button" aria-label={t("取消页面标记")} onClick={() => setPendingPick(null)} className="grid size-6 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={13} /></button>
      </div>
      <label className="sr-only" htmlFor="browser-page-annotation">{t(`给 Atlas 的页面批注`)}</label>
      <textarea id="browser-page-annotation" autoFocus value={annotation} onChange={(event) => setAnnotation(event.target.value)} rows={2} placeholder={t("补充想怎么修改或关注什么（可选）")} className="mt-2 min-h-12 w-full resize-y rounded-lg bg-sunken px-2.5 py-2 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" onKeyDown={(event) => {
        if (event.defaultPrevented || isImeComposing(event)) return;
        if (event.key === 'Escape') { event.preventDefault(); setPendingPick(null); }
        if ((event.ctrlKey || event.metaKey) && isSubmitEnter(event)) { event.preventDefault(); finishPick(); }
      }} />
      <div className="mt-2 flex justify-end gap-2">
        <button type="button" onClick={() => setPendingPick(null)} className="h-7 rounded-lg px-2.5 text-[12px] text-fg-3 hover:bg-hover hover:text-fg">{t(`取消`)}</button>
        {onAsk && <button type="button" onClick={() => {
          if (!pendingPick) return;
          const reference = { ...pendingPick, screenshot: undefined };
          const note = annotation.trim();
          onAsk(`请查看并处理我在浏览器中引用的页面${reference.kind === 'element' ? '元素' : '区域'}。${note ? `我的要求：${note}\n\n` : ''}网页引用（JSON）：\n${JSON.stringify(reference, null, 2)}`);
          setPendingPick(null); setAnnotation('');
        }} className="h-7 rounded-lg px-2.5 text-[12px] text-fg-2 hover:bg-hover">{t("直接发给 Agent")}</button>}
        <button type="button" onClick={finishPick} className="primary-fill h-7 rounded-lg px-2.5 text-[12px]">{t(`添加到输入框`)}</button>
      </div>
    </section>}
    {apiBaseUrl && <div className="shrink-0 border-t border-line pt-1.5">
      <button type="button" onClick={() => setRecorderOpen((value) => !value)} aria-expanded={recorderOpen}
        className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[12.5px] text-fg-3 hover:bg-hover hover:text-fg">
        <ScrollText size={13} />{recorderOpen ? t("收起操作录制") : t("操作录制（可存成技能）")}
      </button>
      {recorderOpen && <BrowserRecorderPanel apiBaseUrl={apiBaseUrl} runId={runId} events={events} userSteps={recordedUserSteps}
        onRecordingChange={(recording, id) => { if (recording) setRecordedUserSteps([]); setUserRecordingId(recording ? id : null); }}
        className="mt-2 max-h-72 overflow-auto pr-1" />}
    </div>}
  </div>;
}
