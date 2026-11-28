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
  type BrowserHostSource,
  type BrowserHostState,
  type BrowserHostStateResult,
  type BrowserHostTab,
} from '../shared/ipc.js';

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
  findInPage(query: string, options?: BrowserHostFindOptions): number;
  stopFindInPage(action: BrowserHostFindStopAction): void;
  openDevTools(): void;
  destroy(): void;
}

export type BrowserHostViewEvent =
  | { type: 'loading'; loading: boolean; url?: string; canGoBack?: boolean; canGoForward?: boolean }
  | { type: 'navigated'; url: string; canGoBack?: boolean; canGoForward?: boolean }
  | { type: 'title'; title: string }
  | { type: 'failed'; code: number; description: string; url: string }
  | { type: 'find'; activeMatchOrdinal: number; matches: number }
  | { type: 'blocked'; url: string; reason: 'invalid-url' | 'url-credentials' };

export interface BrowserHostDriver {
  createView(input: { tabId: string; url: string; onEvent: (event: BrowserHostViewEvent) => void }): BrowserHostView;
  attachView(view: BrowserHostView, bounds: BrowserHostBounds): void;
  detachView(view: BrowserHostView): void;
  setViewBounds(view: BrowserHostView, bounds: BrowserHostBounds): void;
}

export interface BrowserHostOptions {
  readonly driver: BrowserHostDriver;
  readonly maxTabs?: number;
  readonly residentLimit?: number;
  readonly onEvent?: (event: BrowserHostEvent) => void;
  readonly now?: () => number;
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
  private readonly now: () => number;
  private readonly tabsById = new Map<string, TabEntry>();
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
      zoom: 1, lastActivatedAt: this.now(), view: null, attached: false,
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
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    if (!this.safe(tab.view, 'canGoBack')) return failure('no-history', '页面没有可返回的历史记录。');
    try { tab.view.goBack(); } catch { return failure('internal', '无法返回上一页。'); }
    return { ok: true, ...this.state() };
  }

  forward(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    if (!this.safe(tab.view, 'canGoForward')) return failure('no-history', '页面没有可前进的历史记录。');
    try { tab.view.goForward(); } catch { return failure('internal', '无法前进到下一页。'); }
    return { ok: true, ...this.state() };
  }

  reload(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try { tab.view.reload(); } catch { return failure('internal', '无法刷新页面。'); }
    return { ok: true, ...this.state() };
  }

  stop(id: string): BrowserHostStateResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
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
    const view = tab.view ?? this.ensureView(tab);
    if (!view) return Promise.resolve(failure('not-resident', '浏览器标签当前没有活动视图。'));
    return view.capturePage()
      .then((image) => ({ ok: true as const, dataUrl: image.toDataURL() }))
      .catch((error: unknown) => failure('internal', error instanceof Error ? error.message : String(error)));
  }

  find(id: string, query: string, options: BrowserHostFindOptions = {}): BrowserHostFindResult {
    if (typeof query !== 'string' || query.length > 1000) return failure('invalid-request', '查找内容无效。');
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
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
    if (!tab.view) return failure('not-resident', '浏览器标签当前没有活动视图。');
    try { tab.view.stopFindInPage(action); } catch { /* page already gone */ }
    return { ok: true };
  }

  openDevTools(id: string): BrowserHostOkResult {
    const tab = this.tabsById.get(id);
    if (!tab) return failure('unknown-tab', '浏览器标签不存在。');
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

  /** Destroy every WebContents and forget all tabs (window close / app quit). */
  dispose(): void {
    if (this.disposed) return;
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
      live: Boolean(tab.view),
      webContentsId: tab.view?.webContentsId ?? 0,
    };
  }

  private emit(type: BrowserHostEventType, extra: Partial<BrowserHostEvent> = {}): void {
    if (!this.onEvent) return;
    const state = this.state();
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
    for (const tab of this.tabsById.values()) if (tab.view) count += 1;
    return count;
  }

  private ensureView(tab: TabEntry): BrowserHostView | null {
    if (this.disposed || !tab.url) return null;
    if (tab.view) return tab.view;
    while (this.residentViewCount() >= this.residentLimit) {
      const victim = [...this.tabsById.values()]
        .filter((candidate) => candidate.view && candidate.id !== this.activeId && !candidate.attached)
        .sort((left, right) => left.lastActivatedAt - right.lastActivatedAt)[0];
      if (!victim) break;
      this.destroyView(victim);
    }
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
    this.detach(tab);
    tab.view = null;
    tab.attached = false;
    try {
      const current = view.getURL();
      if (current && (current.startsWith('http:') || current.startsWith('https:'))) tab.url = current;
    } catch { /* destroyed views have no URL */ }
    try { view.destroy(); } catch { /* already destroyed with its window */ }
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
      case 'blocked':
        this.emit('blocked', { tabId, blocked: { url: event.url, reason: event.reason } });
        return;
    }
  }
}