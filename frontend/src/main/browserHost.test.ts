import { describe, expect, it } from 'vitest';
import {
  BrowserHost,
  type BrowserHostDriver,
  type BrowserHostView,
  type BrowserHostViewEvent,
} from './browserHost.js';
import type { BrowserHostBounds, BrowserHostEvent } from '../shared/ipc.js';

/** Fake WebContentsView: records navigation/attachment/destruction without Electron. */
class FakeView implements BrowserHostView {
  private static nextId = 1;
  readonly webContentsId = FakeView.nextId++;
  readonly loaded: string[] = [];
  currentUrl: string;
  destroyed = false;
  backCalls = 0;
  forwardCalls = 0;
  reloadCalls = 0;
  stopCalls = 0;
  zoomFactor = 1;
  goBackPossible = false;
  goForwardPossible = false;
  findCalls = 0;

  constructor(private readonly emitViewEvent: (event: BrowserHostViewEvent) => void, initialUrl: string) {
    this.currentUrl = initialUrl;
  }

  loadURL(url: string): void { this.loaded.push(url); this.currentUrl = url; }
  goBack(): void { this.backCalls += 1; }
  goForward(): void { this.forwardCalls += 1; }
  reload(): void { this.reloadCalls += 1; }
  stop(): void { this.stopCalls += 1; }
  canGoBack(): boolean { return this.goBackPossible; }
  canGoForward(): boolean { return this.goForwardPossible; }
  getURL(): string { return this.currentUrl; }
  setZoomFactor(factor: number): void { this.zoomFactor = factor; }
  async executeJavaScript(code: string): Promise<unknown> { return { code }; }
  async capturePage(): Promise<{ toDataURL(): string }> {
    return { toDataURL: () => 'data:image/png;base64,AAAA' };
  }
  findInPage(): number { this.findCalls += 1; return 1; }
  stopFindInPage(): void { /* no-op */ }
  openDevTools(): void { /* no-op */ }
  destroy(): void { this.destroyed = true; }

  emit(event: BrowserHostViewEvent): void { this.emitViewEvent(event); }
}

class FakeDriver implements BrowserHostDriver {
  readonly views: FakeView[] = [];
  readonly children = new Set<number>();
  readonly attachCalls: Array<{ id: number; bounds: BrowserHostBounds }> = [];
  readonly detachCalls: number[] = [];

  createView(input: { tabId: string; url: string; onEvent: (event: BrowserHostViewEvent) => void }): BrowserHostView {
    const view = new FakeView(input.onEvent, input.url);
    this.views.push(view);
    return view;
  }
  attachView(view: BrowserHostView, bounds: BrowserHostBounds): void {
    this.children.add(view.webContentsId);
    this.attachCalls.push({ id: view.webContentsId, bounds });
  }
  detachView(view: BrowserHostView): void {
    this.children.delete(view.webContentsId);
    this.detachCalls.push(view.webContentsId);
  }
  setViewBounds(): void { /* recorded by attachCalls for this slice */ }

  view(tabIndex = 0): FakeView {
    const view = this.views[tabIndex];
    if (!view) throw new Error(`no fake view at index ${tabIndex}`);
    return view;
  }
}

function makeHost(options: { maxTabs?: number; residentLimit?: number } = {}) {
  const driver = new FakeDriver();
  const events: BrowserHostEvent[] = [];
  const host = new BrowserHost({
    driver,
    onEvent: (event) => events.push(event),
    ...(options.maxTabs !== undefined ? { maxTabs: options.maxTabs } : {}),
    ...(options.residentLimit !== undefined ? { residentLimit: options.residentLimit } : {}),
  });
  return { host, driver, events };
}

const VISIBLE_BOUNDS: BrowserHostBounds = { x: 0, y: 80, width: 900, height: 600 };

describe('BrowserHost tab ceiling', () => {
  it('accepts 32 user tabs and rejects the 33rd with a clear tab-limit error', () => {
    const { host, driver } = makeHost({ maxTabs: 32, residentLimit: 4 });
    for (let index = 0; index < 32; index += 1) {
      const created = host.create({
        url: `https://site-${index}.example.test/`, source: 'user', activate: index === 0,
      });
      expect(created.ok, `tab ${index} should be accepted`).toBe(true);
    }
    expect(host.list().tabs).toHaveLength(32);

    const overflow = host.create({ url: 'https://overflow.example.test/', source: 'user' });
    expect(overflow).toMatchObject({ ok: false, code: 'tab-limit' });
    if (!overflow.ok) expect(overflow.message).toContain('32');
    expect(host.list().tabs).toHaveLength(32);
    // Residency only caps live WebContents; every tab record survives.
    expect(driver.views.length).toBe(32);
    expect(driver.views.filter((view) => !view.destroyed).length).toBeLessThanOrEqual(4);
  });
});

describe('BrowserHost agent open reuse', () => {
  it('reuses the same-origin tab for agent opens but lets a user open a duplicate origin', () => {
    const { host, driver } = makeHost();
    const first = host.create({ url: 'https://example.test/first', source: 'user' });
    expect(first.ok).toBe(true);
    if (!first.ok) return;
    expect(first.reused).toBe(false);

    const agent = host.create({ url: 'https://example.test/second', source: 'agent' });
    expect(agent).toMatchObject({ ok: true, reused: true });
    expect(agent.ok && agent.tabs).toHaveLength(1);
    expect(host.list().tabs[0].url).toBe('https://example.test/second');
    expect(driver.view(0).loaded).toEqual(['https://example.test/first', 'https://example.test/second']);

    const otherSite = host.create({ url: 'https://other.example.test/', source: 'agent' });
    expect(otherSite).toMatchObject({ ok: true, reused: false });
    expect(host.list().tabs).toHaveLength(2);

    const userSameSite = host.create({ url: 'https://example.test/third', source: 'user' });
    expect(userSameSite).toMatchObject({ ok: true, reused: false });
    expect(host.list().tabs).toHaveLength(3);
  });
});

describe('BrowserHost navigation policy', () => {
  it('rejects non-http(s), credentialed, and unknown-tab navigations without changing state', () => {
    const { host } = makeHost();
    expect(host.create({ url: 'javascript:alert(1)' })).toMatchObject({ ok: false, code: 'invalid-url' });
    expect(host.create({ url: 'file:///C:/secret.txt' })).toMatchObject({ ok: false, code: 'invalid-url' });
    expect(host.create({ url: 'https://user:secret@example.test/' })).toMatchObject({ ok: false, code: 'url-credentials' });

    const created = host.create({ url: 'https://safe.example.test/page', source: 'user' });
    expect(created.ok).toBe(true);
    if (!created.ok) return;

    expect(host.navigate(created.tab.id, 'file:///C:/secret.txt')).toMatchObject({ ok: false, code: 'invalid-url' });
    expect(host.navigate(created.tab.id, 'https://user:secret@safe.example.test/')).toMatchObject({ ok: false, code: 'url-credentials' });
    expect(host.list().tabs[0].url).toBe('https://safe.example.test/page');
    expect(host.navigate('missing-tab', 'https://safe.example.test/')).toMatchObject({ ok: false, code: 'unknown-tab' });
  });

  it('reports no history instead of navigating a non-resident or fresh tab backwards', () => {
    const { host, driver } = makeHost();
    const created = host.create({ url: 'https://safe.example.test/', source: 'user' });
    if (!created.ok) throw new Error('expected a tab');
    expect(host.back(created.tab.id)).toMatchObject({ ok: false, code: 'no-history' });
    driver.view().goBackPossible = true;
    expect(host.back(created.tab.id).ok).toBe(true);
    expect(driver.view().backCalls).toBe(1);
  });
});

describe('BrowserHost close and residency', () => {
  it('switches tabs by detaching without destroying WebContents, and close releases them', () => {
    const { host, driver } = makeHost();
    host.setBounds(VISIBLE_BOUNDS, true);
    const first = host.create({ url: 'https://a.example.test/', activate: true });
    const second = host.create({ url: 'https://b.example.test/', activate: true });
    if (!first.ok || !second.ok) throw new Error('expected two tabs');

    // Creating the second active tab detached the first but kept its WebContents.
    expect(driver.children.size).toBe(1);
    expect(driver.children.has(driver.view(1).webContentsId)).toBe(true);
    expect(driver.views.filter((view) => view.destroyed)).toHaveLength(0);

    host.close(second.tab.id);
    expect(driver.view(1).destroyed).toBe(true);
    expect(host.list().tabs).toHaveLength(1);
    // The remaining tab becomes active and is re-attached.
    expect(host.list().activeId).toBe(first.tab.id);
    expect(driver.children.has(driver.view(0).webContentsId)).toBe(true);

    host.close(first.tab.id);
    expect(driver.view(0).destroyed).toBe(true);
    expect(driver.children.size).toBe(0);
    expect(host.list()).toMatchObject({ tabs: [], activeId: null });
  });

  it('detaches the active view when the panel hides and re-attaches it at the new bounds', () => {
    const { host, driver } = makeHost();
    const created = host.create({ url: 'https://a.example.test/', activate: true });
    if (!created.ok) throw new Error('expected a tab');

    host.setBounds(VISIBLE_BOUNDS, true);
    expect(driver.children.size).toBe(1);
    const id = driver.view().webContentsId;

    host.setBounds(VISIBLE_BOUNDS, false);
    expect(driver.children.size).toBe(0);
    expect(driver.view().destroyed).toBe(false);

    const moved = { x: 120, y: 160, width: 640, height: 400 };
    host.setBounds(moved, true);
    expect(driver.children.has(id)).toBe(true);
    expect(driver.attachCalls.at(-1)?.bounds).toEqual(moved);
  });

  it('keeps tab records but evicts least-recent background WebContents beyond the residency cap', () => {
    const { host, driver } = makeHost({ residentLimit: 2 });
    host.setBounds(VISIBLE_BOUNDS, true);
    const first = host.create({ url: 'https://a.example.test/', activate: true });
    const second = host.create({ url: 'https://b.example.test/', activate: false });
    const third = host.create({ url: 'https://c.example.test/', activate: false });
    if (!first.ok || !second.ok || !third.ok) throw new Error('expected three tabs');

    const live = new Map(host.list().tabs.map((tab) => [tab.id, tab.live]));
    expect(live.get(first.tab.id)).toBe(true);
    expect(live.get(third.tab.id)).toBe(true);
    expect(live.get(second.tab.id)).toBe(false);
    expect(host.list().tabs).toHaveLength(3);
    expect(driver.views.filter((view) => view.destroyed)).toHaveLength(1);

    // Activating the evicted tab recreates its view at the remembered URL.
    expect(host.activate(second.tab.id).ok).toBe(true);
    const reactivated = driver.views.at(-1)!;
    expect(reactivated.loaded).toEqual(['https://b.example.test/']);
    expect(host.list().tabs.find((tab) => tab.id === second.tab.id)?.live).toBe(true);
  });
});

describe('BrowserHost view events', () => {
  it('projects loading, title, URL and history state into the tab snapshot', () => {
    const { host, driver, events } = makeHost();
    const created = host.create({ url: 'https://example.test/', activate: true });
    if (!created.ok) throw new Error('expected a tab');
    const view = driver.view();

    view.emit({ type: 'loading', loading: true });
    expect(host.list().tabs[0].loading).toBe(true);
    view.emit({ type: 'navigated', url: 'https://example.test/next', canGoBack: true, canGoForward: false });
    expect(host.list().tabs[0]).toMatchObject({ url: 'https://example.test/next', canGoBack: true, loading: true });
    view.emit({ type: 'title', title: 'Example page' });
    expect(host.list().tabs[0].title).toBe('Example page');
    view.emit({ type: 'loading', loading: false, url: 'https://example.test/next', canGoBack: true, canGoForward: false });
    expect(host.list().tabs[0].loading).toBe(false);

    expect(events.map((event) => event.type)).toEqual(
      expect.arrayContaining(['created', 'loading', 'navigated', 'title']),
    );
  });
});