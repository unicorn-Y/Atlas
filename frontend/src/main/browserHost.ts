/**
 * WebContentsView tab host, pure lifecycle core.
 *
 * Everything here is Electron-free: the host owns tab records, the 32-tab ceiling,
 * same-origin reuse for agent-initiated opens, visibility switching and the
 * WebContents residency cap. `browserHostElectron.ts` supplies the driver that
 * really creates/attaches/destroys WebContentsViews, which keeps this module
 * testable without a GUI (and without mocking `electron`).
 */

import {
  BROWSER_HOST_MAX_TABS,
  BROWSER_HOST_RESIDENT_LIMIT,
  type BrowserCdpActionResult,
  type BrowserCdpAttachResult,
  type BrowserCdpSnapshotOptions,
  type BrowserCdpSnapshotResult,
  type BrowserCdpStateResult,
  type BrowserCdpTypeOptions,
  type BrowserCdpViewportResult,
  type BrowserHostBounds,
  type BrowserHostCreateInput,
  type BrowserHostCreateResult,
  type BrowserHostEvent,
  type BrowserHostEventType,
  type BrowserHostFailure,
  type BrowserHostFailureCode,
  type BrowserHostFindOptions,
  type BrowserHostFindResult,
  type BrowserHostFindStopAction,
  type BrowserHostOkResult,
  type BrowserHostPdfOptions,
  type BrowserHostPdfResult,
  type BrowserHostSource,
  type BrowserHostState,
  type BrowserHostStateResult,
  type BrowserHostTab,
} from '../shared/ipc.js';
import { BrowserCdpBridge, type BrowserCdpTarget } from './browserCdpBridge.js';
import type { BrowserTabResidencyLease } from './browserTabResidency.js';

export const MAX_BROWSER_HOST_TABS = BROWSER_HOST_MAX_TABS;
export const MAX_RESIDENT_BROWSER_HOST_TABS = BROWSER_HOST_RESIDENT_LIMIT;

export type BrowserHostUrlInspection =
  | { ok: true; url: string; origin: string }
  | { ok: false; code: 'invalid-url' | 'url-credentials'; message: string };

/** The single URL gate for the host: plain http(s), a real hostname, no credentials. */
export function inspectBrowserHostUrl(raw: unknown): BrowserHostUrlInspection {
  if (typeof raw !== 'string' || !raw.trim() || raw.length > 4096) {
    return { ok: false, code: 'invalid-url', message: '只允许打开 HTTP(S) 网页地址。' };
  }
  let parsed: URL;
  try {
    parsed = new URL(raw.trim());
  } catch {
    return { ok: false, code: 'invalid-url', message: '只允许打开 HTTP(S) 网页地址。' };
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return { ok: false, code: 'invalid-url', message: '只允许打开 HTTP(S) 网页地址。' };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, code: 'url-credentials', message: '不允许打开包含用户名或密码的网址。' };
  }
  if (!parsed.hostname) {
    return { ok: false, code: 'invalid-url', message: '只允许打开 HTTP(S) 网页地址。' };
  }
  return { ok: true, url: parsed.href, origin: parsed.origin };
}

/** Tab ids travel over IPC; keep them short and shell-safe. */
export function normalizeBrowserHostTabId(value: unknown): string | null {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value) ? value : null;
}

export function normalizeBrowserHostBounds(value: unknown): BrowserHostBounds | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const numbers = [raw.x, raw.y, raw.width, raw.height];
  if (!numbers.every((item) => typeof item === 'number' && Number.isFinite(item))) return null;
  const clamp = (item: number, min: number, max: number) => Math.max(min, Math.min(max, Math.round(item)));
  return {
    x: clamp(raw.x as number, -20_000, 20_000),
    y: clamp(raw.y as number, -20_000, 20_000),
    width: clamp(raw.width as number, 0, 20_000),
    height: clamp(raw.height as number, 0, 20_000),
  };
}

/** What the Electron adapter must provide for one tab. Raw view events are normalized here. */
export interface BrowserHostView {
  readonly webContentsId: number;
  loadURL(url: string): void | Promise<unknown>;
  goBack(): void;
  goForward(): void;
  reload(): void;
  stop(): void;
  canGoBack(): boolean;
  canGoForward(): boolean;
  getURL(): string;
  setZoomFactor(factor: number): void;
  executeJavaScript(code: string): Promise<unknown>;
  capturePage(): Promise<{ toDataURL(): string }>;
  /** Electron `webContents.printToPDF`; absent on headless test views. */
  printToPDF?(options?: BrowserHostPdfOptions): Promise<Uint8Array | Buffer | string>;
  /** The Electron WebContents behind this view (used by the WebM recorder grant). */
  getWebContents?(): unknown;
  findInPage(query: string, options?: BrowserHostFindOptions): number;
  stopFindInPage(action: BrowserHostFindStopAction): void;
  openDevTools(): void;
  destroy(): void;
  /**
   * Optional logical suspend: keep the WebContents alive but stop rendering and
   * throttle it. When the driver implements these, residency eviction suspends
   * a tab instead of destroying it; activation resumes the same page.
   */
  suspend?(): void;
  resume?(): void;
}

export type BrowserHostViewEvent =
  | { type: 'loading'; loading: boolean; url?: string; canGoBack?: boolean; canGoForward?: boolean }
  | { type: 'navigated'; url: string; canGoBack?: boolean; canGoForward?: boolean }
  | { type: 'title'; title: string }
  | { type: 'failed'; code: number; description: string; url: string }
  | { type: 'find'; activeMatchOrdinal: number; matches: number }
  | { type: 'crashed'; reason: string; exitCode?: number }
  | { type: 'blocked'; url: string; reason: 'invalid-url' | 'url-credentials' };

export interface BrowserHostDriver {
  createView(input: { tabId: string; url: string; onEvent: (event: BrowserHostViewEvent) => void }): BrowserHostView;
  attachView(view: BrowserHostView, bounds: BrowserHostBounds): void;
  detachView(view: BrowserHostView): void;
  setViewBounds(view: BrowserHostView, bounds: BrowserHostBounds): void;
  /** Optional CDP debugger target owned by this exact view; headless fakes omit it. */
  debugTarget?(view: BrowserHostView): BrowserCdpTarget | null;
}

export interface BrowserHostOptions {
  readonly driver: BrowserHostDriver;
  readonly maxTabs?: number;
  readonly residentLimit?: number;
  readonly onEvent?: (event: BrowserHostEvent) => void;
  /** Called with every state change (and before dispose) so the shell can be persisted. */
  readonly onPersist?: (state: BrowserHostState) => void;
  /** Cross-window residency records; one generation-fenced lease per host. */
  readonly residency?: BrowserTabResidencyLease;
  readonly now?: () => number;
}

/** Minimal durable tab shell: URL, title, and which tab was active. */
export interface BrowserHostShell {
  url: string;
  title?: string;
  active?: boolean;
}

interface TabEntry {
  id: string;
  url: string;
  title: string;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
  zoom: number;
  lastActivatedAt: number;
  view: BrowserHostView | null;
  attached: boolean;
  /** The view exists but was logically suspended by the residency cap. */
  suspended: boolean;
}

function failure(code: BrowserHostFailureCode, message: string): BrowserHostFailure {
  return { ok: false, code, message };
}

function titleForUrl(url: string): string {
  if (!url) return '';
  try { return new URL(url).host || url; } catch { return url; }
}

function originOf(url: string): string {
  try { return new URL(url).origin; } catch { return ''; }
}

export class BrowserHost {
  private readonly driver: BrowserHostDriver;
  private readonly maxTabs: number;
  private readonly residentLimit: number;
  private readonly onEvent: ((event: BrowserHostEvent) => void) | undefined;
  private readonly onPersist: ((state: BrowserHostState) => void) | undefined;
  private readonly residency: BrowserTabResidencyLease | undefined;
  private readonly now: () => number;
  private readonly tabsById = new Map<string, TabEntry>();
  private readonly cdp = new BrowserCdpBridge();
  private activeId: string | null = null;
  private bounds: BrowserHostBounds = { x: 0, y: 0, width: 0, height: 0 };
  private visible = false;
  private nextGeneratedId = 1;
  private disposed = false;

  constructor(options: BrowserHostOptions) {
    this.driver = options.driver;
    this.maxTabs = Math.max(1, Math.min(MAX_BROWSER_HOST_TABS, options.maxTabs ?? MAX_BROWSER_HOST_TABS));
    this.residentLimit = Math.max(1, Math.min(this.maxTabs, options.residentLimit ?? MAX_RESIDENT_BROWSER_HOST_TABS));
    this.onEvent = options.onEvent;
    this.onPersist = options.onPersist;
    this.residency = options.residency;
    this.now = options.now ?? Date.now;
  }

  /** Complete tab snapshot; the panel reconciles from this after every change. */
  state(): BrowserHostState {
    return {
      tabs: [...this.tabsById.values()].map((tab) => this.snapshot(tab)),
      activeId: this.activeId,
    };
  }

  list(): { ok: true } & BrowserHostState {
    return { ok: true, ...this.state() };
  }

  /**
   * Rehydrate tab records (no WebContents) after a window/app restart. Views are
   * created lazily when a restored tab becomes visible, so startup stays cheap
   * and a broken page cannot block the whole shell restore.
   */
  restoreShells(shells: readonly BrowserHostShell[]): BrowserHostStateResult {
    if (this.disposed) return failure('host-unavailable', '浏览器宿主已关闭。');
    if (this.tabsById.size > 0) return failure('invalid-request', '只能在空的浏览器宿主中恢复标签。');
    if (!Array.isArray(shells) || !shells.length) return { ok: true, ...this.state() };
    let activeId: string | null = null;
    for (const shell of shells.slice(0, this.maxTabs)) {
      if (!shell || typeof shell.url !== 'string') continue;
      const checked = inspectBrowserHostUrl(shell.url);
      if (!checked.ok) continue;
      const id = this.nextId();
      const tab: TabEntry = {
        id,
        url: checked.url,
        title: (typeof shell.title === 'string' ? shell.title.slice(0, 300) : '') || titleForUrl(checked.url),
        loading: false,
        canGoBack: false,
        canGoForward: false,
        zoom: 1,
        lastActivatedAt: this.now(),
        view: null,
        attached: false,
        suspended: false,
      };
      this.tabsById.set(id, tab);
      if (shell.active === true && activeId === null) activeId = id;
    }
    if (!this.tabsById.size) return { ok: true, ...this.state() };
    this.activeId = activeId ?? this.mostRecentTab()?.id ?? null;
    this.emit('state');
    return { ok: true, ...this.state() };
  }

  create(input: BrowserHostCreateInput = {}): BrowserHostCreateResult {
    const source: BrowserHostSource = input.source === 'agent' ? 'agent' : 'user';
    let url = '';
    if (typeof input.url === 'string' && input.url.trim()) {
      const checked = inspectBrowserHostUrl(input.url);
      if (!checked.ok) return failure(checked.code, checked.message);
      url = checked.url;
    } else if (source === 'agent') {
      return failure('invalid-url', 'Agent 打开网页时必须提供合法的 HTTP(S) 地址。');
    }

    const requestedId = normalizeBrowserHostTabId(input.id);
    if (requestedId) {
      const existing = this.tabsById.get(requestedId);
      if (existing) {
        // Re-issuing the same panel tab id is an idempotent open, not a duplicate tab.
        if (!url) return failure('invalid-request', '这个浏览器标签已经存在。');
        const navigated = this.navigate(requestedId, url);
        if (!navigated.ok) return navigated;
        if (input.activate !== false) this.activate(requestedId);
        const tab = this.tabsById.get(requestedId)!;
        return { ok: true, tab: this.snapshot(tab), reused: true, ...this.state() };
      }
    }

    // Agent opens are site-scoped: reuse the existing tab for the same origin.
    if (source === 'agent' && url) {
      const origin = originOf(url);
      const candidates = origin
        ? [...this.tabsById.values()].filter((tab) => tab.url && originOf(tab.url) === origin)
        : [];
      // Prefer the tab the user is looking at, then the most recently used same-site tab.
      const reusable = candidates.find((tab) => tab.id === this.activeId)
        ?? candidates.sort((left, right) => right.lastActivatedAt - left.lastActivatedAt)[0];
      if (reusable) {
        const navigated = this.navigate(reusable.id, url);
        if (!navigated.ok) return navigated;
        if (input.activate !== false) this.activate(reusable.id);
        const tab = this.tabsById.get(reusable.id)!;
        return { ok: true, tab: this.snapshot(tab), reused: true, ...this.state() };
      }
    }

    if (this.tabsById.size >= this.maxTabs) {
      return failure('tab-limit', `浏览器标签已达到 ${this.maxTabs} 个上限；请先关闭一个标签。`);
    }

    let id = requestedId;
    if (!id || this.tabsById.has(id)) id = this.nextId();
    const tab: TabEntry = {
      id, url, title: titleForUrl(url), loading: false, canGoBack: false, canGoForward: false,
      zoom: 1, lastActivatedAt: this.now(), view: null, attached: false, suspended: false,
    };
    this.tabsById.set(id, tab);
    const activate = input.activate !== false;
    if (activate) this.setActive(tab);
    if (url) {
      const view = this.ensureView(tab);
      if (!view) {
        this.tabsById.delete(id);
        if (this.activeId === id) this.activeId = this.mostRecentTab()?.id ?? null;
        if (this.visible) this.setBounds(this.bounds, true);
        return failure('internal', '无法创建浏览器视图。');
      }
      if (activate && this.visible) this.attach(tab);
    }
    this.emit('created', { tabId: id, url });
    return { ok: true, tab: this.snapshot(tab), reused: false, ...this.state() };
  }

  navigate(id: string, rawUrl: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    const checked = inspectBrowserHostUrl(rawUrl);
    if (!checked.ok) return failure(checked.code, checked.message);
    this.cdp.noteNavigation(id);
    const previous = { url: tab.url, title: tab.title, loading: tab.loading };
    tab.url = checked.url;
    tab.title = titleForUrl(checked.url);
    tab.loading = true;
    const alreadyLive = Boolean(tab.view);
    const view = this.ensureView(tab);
    if (!view) {
      tab.url = previous.url;
      tab.title = previous.title;
      tab.loading = previous.loading;
      return failure('internal', '无法创建浏览器视图。');
    }
    if (this.activeId === id && this.visible) this.attach(tab);
    if (alreadyLive) this.loadViewUrl(tab, checked.url);
    this.emit('navigated', { tabId: id, url: checked.url });
    return { ok: true, ...this.state() };
  }

  back(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    if (!this.safe(tab.view, 'canGoBack')) return failure('no-history', '页面没有可返回的历史记录。');
    this.cdp.noteNavigation(id);
    try { tab.view.goBack(); } catch { return failure('internal', '无法返回上一页。'); }
    return { ok: true, ...this.state() };
  }

  forward(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    if (!this.safe(tab.view, 'canGoForward')) return failure('no-history', '页面没有可前进的历史记录。');
    this.cdp.noteNavigation(id);
    try { tab.view.goForward(); } catch { return failure('internal', '无法前进到下一页。'); }
    return { ok: true, ...this.state() };
  }

  reload(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    this.cdp.noteNavigation(id);
    try { tab.view.reload(); } catch { return failure('internal', '无法刷新页面。'); }
    return { ok: true, ...this.state() };
  }

  stop(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try { tab.view.stop(); } catch { /* stopping an already-stopped page is harmless */ }
    return { ok: true, ...this.state() };
  }

  close(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    const active = this.activeId === id;
    this.destroyView(tab);
    this.tabsById.delete(id);
    if (active) {
      const next = this.mostRecentTab();
      this.activeId = next?.id ?? null;
      if (next) {
        next.lastActivatedAt = this.now();
        if (this.visible && next.url) {
          this.ensureView(next);
          this.attach(next);
        }
      }
    }
    this.emit('closed', { tabId: id, url: tab.url });
    return { ok: true, ...this.state() };
  }

  activate(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    this.setActive(tab);
    if (this.visible && tab.url) {
      if (!this.ensureView(tab)) return failure('internal', '无法创建浏览器视图。');
      this.attach(tab);
    }
    this.emit('activated', { tabId: id });
    return { ok: true, ...this.state() };
  }

  /**
   * Position the active view in the window content area. `visible=false` detaches
   * the child view (it stays alive) so panel switching never destroys page state.
   */
  setBounds(bounds: BrowserHostBounds, visible = true): void {
    if (this.disposed) return;
    const normalized = normalizeBrowserHostBounds(bounds);
    if (!normalized) return;
    this.bounds = normalized;
    const active = this.activeId ? this.tabsById.get(this.activeId) : undefined;
    if (!visible) {
      this.visible = false;
      if (active) this.detach(active);
      return;
    }
    const wasVisible = this.visible;
    this.visible = true;
    if (!active || !active.url) return;
    if (!this.ensureView(active)) return;
    if (!active.attached || !wasVisible) this.attach(active);
    else if (active.attached) this.driver.setViewBounds(active.view!, normalized);
  }

  async execute(id: string, code: string): Promise<{ ok: true; value: unknown } | BrowserHostFailure> {
    if (typeof code !== 'string' || code.length > 2_000_000) return failure('invalid-request', '脚本内容无效。');
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    const view = tab.view ?? this.ensureView(tab);
    if (!view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try {
      return { ok: true, value: await view.executeJavaScript(code) };
    } catch (error) {
      return failure('internal', error instanceof Error ? error.message : String(error));
    }
  }

  capture(id: string): Promise<{ ok: true; dataUrl: string } | BrowserHostFailure> {
    const tab = this.tabsById.get(id);
    if (!tab) return Promise.resolve(failure('unknown-tab', '浏览器标签不存在。'));
    if (tab.suspended) this.resumeView(tab);
    const view = tab.view ?? this.ensureView(tab);
    if (!view) return Promise.resolve(failure('not-resident', '浏览器标签当前没有活动视图。'));
    return view.capturePage()
      .then((image) => ({ ok: true as const, dataUrl: image.toDataURL() }))
      .catch((error: unknown) => failure('internal', error instanceof Error ? error.message : String(error)));
  }

  /** Render the tab to a real PDF through Electron's `printToPDF`. */
  async printPdf(id: string, options: BrowserHostPdfOptions = {}): Promise<BrowserHostPdfResult> {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    const view = tab.view ?? this.ensureView(tab);
    if (!view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    if (typeof view.printToPDF !== 'function') {
      return failure('pdf-unavailable', '当前浏览器视图不支持 PDF 导出。');
    }
    try {
      const result = await view.printToPDF(options);
      const data = typeof result === 'string'
        ? result
        : Buffer.from(result ?? new Uint8Array()).toString('base64');
      const bytes = typeof result === 'string'
        ? Math.floor((result.length * 3) / 4)
        : (result as Uint8Array | undefined)?.byteLength ?? 0;
      if (!data || bytes <= 0) return failure('export-failed', 'PDF 导出没有生成内容。');
      if (bytes > 64 * 1024 * 1024) return failure('export-failed', 'PDF 导出超出大小限制。');
      return { ok: true, dataBase64: data, bytes };
    } catch (error) {
      return failure('export-failed', error instanceof Error ? error.message : String(error));
    }
  }

  /** Raw WebContents for the WebM recorder's display-media grant (main-only). */
  recordingSource(id: string): unknown | null {
    const tab = this.tabsById.get(id);
    const view = tab?.view;
    if (!view || typeof view.getWebContents !== 'function') return null;
    try { return view.getWebContents(); } catch { return null; }
  }

  find(id: string, query: string, options: BrowserHostFindOptions = {}): BrowserHostFindResult {
    if (typeof query !== 'string' || query.length > 1000) return failure('invalid-request', '查找内容无效。');
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try {
      return { ok: true, requestId: tab.view.findInPage(query, options) };
    } catch (error) {
      return failure('internal', error instanceof Error ? error.message : String(error));
    }
  }

  stopFind(id: string, action: BrowserHostFindStopAction): BrowserHostOkResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try { tab.view.stopFindInPage(action); } catch { /* page already gone */ }
    return { ok: true };
  }

  openDevTools(id: string): BrowserHostOkResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try { tab.view.openDevTools(); } catch { return failure('internal', '无法打开开发者工具。'); }
    return { ok: true };
  }

  setZoom(id: string, factor: number): BrowserHostOkResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (typeof factor !== 'number' || !Number.isFinite(factor)) return failure('invalid-request', '缩放比例无效。');
    tab.zoom = Math.max(0.25, Math.min(5, Math.round(factor * 100) / 100));
    if (tab.view) {
      try { tab.view.setZoomFactor(tab.zoom); } catch { /* view may be tearing down */ }
    }
    return { ok: true };
  }

  // ---------------------------------------------------------------------------
  // Bounded CDP control (Electron `webContents.debugger` bridge).
  // Every method addresses a host tab id; there is no way to reach an arbitrary
  // WebContents, and no evaluate/script command is exposed here.
  // ---------------------------------------------------------------------------

  async cdpAttach(id: string): Promise<BrowserCdpAttachResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.attach(id);
  }

  async cdpDetach(id: string): Promise<BrowserHostOkResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.detach(id);
  }

  async cdpSnapshot(id: string, options: BrowserCdpSnapshotOptions = {}): Promise<BrowserCdpSnapshotResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.snapshot(id, options);
  }

  async cdpClick(id: string, ref: string): Promise<BrowserCdpActionResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.click(id, ref);
  }

  async cdpType(id: string, ref: string, text: string, options: BrowserCdpTypeOptions = {}): Promise<BrowserCdpActionResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.type(id, ref, text, options);
  }

  async cdpSetViewport(id: string, width: number, height: number): Promise<BrowserCdpViewportResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.setViewport(id, width, height);
  }

  async cdpResetViewport(id: string): Promise<BrowserCdpViewportResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.resetViewport(id);
  }

  async cdpState(id: string): Promise<BrowserCdpStateResult> {
    const guard = this.requireLiveTab(id);
    if (guard) return guard;
    return this.cdp.state(id);
  }

  private requireLiveTab(id: string): BrowserHostFailure | null {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (tab.suspended) this.resumeView(tab);
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    return null;
  }

  /** Destroy every WebContents and forget all tabs (window close / app quit). */
  dispose(): void {
    if (this.disposed) return;
    try { this.onPersist?.(this.state()); } catch { /* persistence must not block quit */ }
    try { this.residency?.close(); } catch { /* residency records are best effort */ }
    this.disposed = true;
    for (const tab of this.tabsById.values()) this.destroyView(tab);
    this.tabsById.clear();
    this.activeId = null;
    this.visible = false;
  }

  private snapshot(tab: TabEntry): BrowserHostTab {
    return {
      id: tab.id,
      url: tab.url,
      title: tab.title,
      loading: tab.loading,
      canGoBack: tab.canGoBack,
      canGoForward: tab.canGoForward,
      live: Boolean(tab.view) && !tab.suspended,
      residency: tab.attached
        ? 'visible'
        : tab.view
          ? tab.suspended ? 'suspended' : 'background'
          : tab.url
            ? 'suspended'
            : 'background',
      webContentsId: tab.view?.webContentsId ?? 0,
    };
  }

  private emit(type: BrowserHostEventType, extra: Partial<BrowserHostEvent> = {}): void {
    const state = this.state();
    if (this.onPersist) {
      try { this.onPersist(state); } catch { /* persistence must not break tab lifecycle */ }
    }
    if (this.residency) {
      try { this.residency.sync(state, type); } catch { /* records must not break lifecycle */ }
    }
    if (!this.onEvent) return;
    try {
      this.onEvent({ type, tabs: state.tabs, activeId: state.activeId, ...extra });
    } catch {
      // A renderer delivery failure must not break tab lifecycle or page navigation.
    }
  }

  private nextId(): string {
    let id = `browser-${this.nextGeneratedId}`;
    while (this.tabsById.has(id)) {
      this.nextGeneratedId += 1;
      id = `browser-${this.nextGeneratedId}`;
    }
    this.nextGeneratedId += 1;
    return id;
  }

  private mostRecentTab(): TabEntry | undefined {
    let candidate: TabEntry | undefined;
    for (const tab of this.tabsById.values()) {
      if (!candidate || tab.lastActivatedAt > candidate.lastActivatedAt) candidate = tab;
    }
    return candidate;
  }

  private setActive(tab: TabEntry): void {
    if (this.activeId === tab.id) {
      tab.lastActivatedAt = this.now();
      return;
    }
    const previous = this.activeId ? this.tabsById.get(this.activeId) : undefined;
    if (previous) this.detach(previous);
    this.activeId = tab.id;
    tab.lastActivatedAt = this.now();
  }

  private residentViewCount(): number {
    let count = 0;
    for (const tab of this.tabsById.values()) if (tab.view && !tab.suspended) count += 1;
    return count;
  }

  /**
   * Keep the resident set inside the cap. The active tab and the tab currently
   * being created/resumed are protected; the least recently used detached
   * background view is suspended (preferred) or destroyed (fallback).
   */
  private enforceResidency(excludeId?: string): void {
    while (this.residentViewCount() >= this.residentLimit) {
      const victim = [...this.tabsById.values()]
        .filter((candidate) => candidate.view && !candidate.suspended
          && candidate.id !== this.activeId && candidate.id !== excludeId && !candidate.attached)
        .sort((left, right) => left.lastActivatedAt - right.lastActivatedAt)[0];
      if (!victim) break;
      if (!this.suspendView(victim)) this.destroyView(victim);
    }
  }

  private ensureView(tab: TabEntry): BrowserHostView | null {
    if (this.disposed || !tab.url) return null;
    if (tab.view) {
      if (tab.suspended) {
        this.resumeView(tab);
        if (tab.view) this.enforceResidency(tab.id);
      }
      return tab.view;
    }
    this.enforceResidency(tab.id);
    try {
      tab.view = this.driver.createView({
        tabId: tab.id,
        url: tab.url,
        onEvent: (event) => this.handleViewEvent(tab.id, event),
      });
    } catch {
      tab.view = null;
      return null;
    }
    tab.suspended = false;
    const debugTarget = this.driver.debugTarget?.(tab.view) ?? null;
    if (debugTarget) this.cdp.registerTab(tab.id, debugTarget);
    if (tab.zoom !== 1) {
      try { tab.view.setZoomFactor(tab.zoom); } catch { /* applied on next load */ }
    }
    this.loadViewUrl(tab, tab.url);
    return tab.view;
  }

  private attach(tab: TabEntry): void {
    if (!this.visible || !tab.view || tab.attached) return;
    try {
      this.driver.attachView(tab.view, this.bounds);
      tab.attached = true;
    } catch { tab.attached = false; }
  }

  private detach(tab: TabEntry): void {
    if (!tab.view || !tab.attached) return;
    try { this.driver.detachView(tab.view); } catch { /* window may already be gone */ }
    tab.attached = false;
  }

  private destroyView(tab: TabEntry): void {
    const view = tab.view;
    if (!view) return;
    this.cdp.releaseTab(tab.id);
    this.detach(tab);
    tab.view = null;
    tab.attached = false;
    tab.suspended = false;
    try {
      const current = view.getURL();
      if (current && (current.startsWith('http:') || current.startsWith('https:'))) tab.url = current;
    } catch { /* destroyed views have no URL */ }
    try { view.destroy(); } catch { /* already destroyed with its window */ }
  }

  /**
   * Logically park one background view. Drivers that expose suspend() keep the
   * WebContents alive with rendering paused; drivers without it fall back to the
   * legacy destruction path and the shell is rebuilt on activation.
   */
  private suspendView(tab: TabEntry): boolean {
    const view = tab.view;
    if (!view || tab.suspended) return Boolean(view);
    if (typeof view.suspend !== 'function') return false;
    this.detach(tab);
    try {
      view.suspend();
    } catch {
      return false;
    }
    tab.suspended = true;
    return true;
  }

  /** Resume a logically suspended view before it is navigated/attached. */
  private resumeView(tab: TabEntry): void {
    if (!tab.view || !tab.suspended) return;
    try {
      tab.view.resume?.();
      tab.suspended = false;
    } catch {
      // A driver that cannot resume must not leave a half-parked tab around.
      this.destroyView(tab);
    }
  }

  private safe(view: BrowserHostView, method: 'canGoBack' | 'canGoForward'): boolean {
    try { return view[method](); } catch { return false; }
  }

  private loadViewUrl(tab: TabEntry, url: string): void {
    if (!tab.view) return;
    try {
      const pending = tab.view.loadURL(url);
      if (pending && typeof (pending as Promise<unknown>).catch === 'function') {
        void (pending as Promise<unknown>).catch(() => undefined);
      }
    } catch {
      // did-fail-load reports the failure; the tab stays addressable.
    }
  }

  private handleViewEvent(tabId: string, event: BrowserHostViewEvent): void {
    const tab = this.tabsById.get(tabId);
    if (!tab) return;
    switch (event.type) {
      case 'loading':
        tab.loading = event.loading;
        if (!event.loading) {
          if (event.url) tab.url = event.url;
          if (typeof event.canGoBack === 'boolean') tab.canGoBack = event.canGoBack;
          if (typeof event.canGoForward === 'boolean') tab.canGoForward = event.canGoForward;
        }
        this.emit('loading', { tabId, loading: event.loading, url: tab.url });
        return;
      case 'navigated':
        this.cdp.noteNavigation(tabId);
        if (event.url) tab.url = event.url;
        if (typeof event.canGoBack === 'boolean') tab.canGoBack = event.canGoBack;
        else if (tab.view) tab.canGoBack = this.safe(tab.view, 'canGoBack');
        if (typeof event.canGoForward === 'boolean') tab.canGoForward = event.canGoForward;
        else if (tab.view) tab.canGoForward = this.safe(tab.view, 'canGoForward');
        this.emit('navigated', { tabId, url: tab.url });
        return;
      case 'title':
        tab.title = event.title.slice(0, 300);
        this.emit('title', { tabId, title: tab.title });
        return;
      case 'failed':
        tab.loading = false;
        this.emit('failed', { tabId, error: { code: event.code, description: event.description, url: event.url } });
        return;
      case 'find':
        this.emit('find', { tabId, find: { activeMatchOrdinal: event.activeMatchOrdinal, matches: event.matches } });
        return;
      case 'crashed': {
        // A dead renderer cannot be reused. Drop the handle and rebuild the same
        // tab at its last committed URL; background tabs rebuild on next activation.
        const dead = tab.view;
        this.cdp.releaseTab(tab.id);
        tab.view = null;
        tab.attached = false;
        tab.suspended = false;
        tab.loading = false;
        try { dead?.destroy(); } catch { /* renderer already gone */ }
        const url = tab.url;
        this.emit('failed', {
          tabId,
          error: {
            code: typeof event.exitCode === 'number' ? event.exitCode : -1,
            description: `页面进程已退出（${event.reason || 'unknown'}）`,
            url,
          },
        });
        if (this.activeId === tab.id && this.visible && url) {
          if (this.ensureView(tab)) {
            this.attach(tab);
            this.emit('state');
          }
        }
        return;
      }
      case 'blocked':
        this.emit('blocked', { tabId, blocked: { url: event.url, reason: event.reason } });
        return;
    }
  }
}