import { describe, expect, it } from 'vitest';
import {
  BrowserHost,
  type BrowserHostDriver,
  type BrowserHostView,
  type BrowserHostViewEvent,
} from './browserHost.js';
import type { BrowserHostBounds, BrowserHostEvent } from '../shared/ipc.js';
import {
  BrowserTabResidencyRegistry,
  type BrowserTabResidencyLease,
} from './browserTabResidency.js';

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
  async printToPDF(): Promise<Uint8Array> {
    return new Uint8Array([0x25, 0x50, 0x44, 0x46]); // "%PDF"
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

/** Fake view with the optional logical suspend seam (no Electron needed). */
class SuspendableView extends FakeView {
  suspendCalls = 0;
  resumeCalls = 0;

  suspend(): void { this.suspendCalls += 1; }
  resume(): void { this.resumeCalls += 1; }
}

class SuspendableDriver extends FakeDriver {
  override createView(input: { tabId: string; url: string; onEvent: (event: BrowserHostViewEvent) => void }): BrowserHostView {
    const view = new SuspendableView(input.onEvent, input.url);
    this.views.push(view);
    return view;
  }
  suspendableView(index = 0): SuspendableView {
    return this.views[index] as SuspendableView;
  }
}

function makeHost(options: { maxTabs?: number; residentLimit?: number; driver?: FakeDriver; residency?: BrowserTabResidencyLease } = {}) {
  const driver = options.driver ?? new FakeDriver();
  const events: BrowserHostEvent[] = [];
  const host = new BrowserHost({
    driver,
    onEvent: (event) => events.push(event),
    ...(options.residency ? { residency: options.residency } : {}),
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
    expect(host.list().tabs[0].residency).toBe('background');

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
    const residency = new Map(host.list().tabs.map((tab) => [tab.id, tab.residency]));
    expect(live.get(first.tab.id)).toBe(true);
    expect(live.get(third.tab.id)).toBe(true);
    expect(live.get(second.tab.id)).toBe(false);
    expect(residency.get(first.tab.id)).toBe('visible');
    expect(residency.get(third.tab.id)).toBe('background');
    expect(residency.get(second.tab.id)).toBe('suspended');
    expect(host.list().tabs).toHaveLength(3);
    expect(driver.views.filter((view) => view.destroyed)).toHaveLength(1);

    // Activating the evicted tab recreates its view at the remembered URL.
    expect(host.activate(second.tab.id).ok).toBe(true);
    const reactivated = driver.views.at(-1)!;
    expect(reactivated.loaded).toEqual(['https://b.example.test/']);
    expect(host.list().tabs.find((tab) => tab.id === second.tab.id)?.live).toBe(true);
    expect(host.list().tabs.find((tab) => tab.id === second.tab.id)?.residency).toBe('visible');
    // Residency rebalances: the least-recent live background tab is suspended
    // and the previously visible tab remains a live background view.
    expect(host.list().tabs.find((tab) => tab.id === first.tab.id)?.residency).toBe('suspended');
    expect(host.list().tabs.find((tab) => tab.id === third.tab.id)?.residency).toBe('background');
  });
});

describe('BrowserHost logical suspend and restore', () => {
  it('suspends the LRU background view instead of destroying it and resumes it on activation', () => {
    const driver = new SuspendableDriver();
    const { host } = makeHost({ residentLimit: 2, driver });
    host.setBounds(VISIBLE_BOUNDS, true);
    const first = host.create({ url: 'https://a.example.test/', activate: true });
    const second = host.create({ url: 'https://b.example.test/', activate: false });
    const third = host.create({ url: 'https://c.example.test/', activate: false });
    if (!first.ok || !second.ok || !third.ok) throw new Error('expected three tabs');

    // Creating the third tab parked the least-recent background view rather
    // than destroying it: the WebContents and its page state stay alive.
    expect(driver.views).toHaveLength(3);
    expect(driver.views.filter((view) => view.destroyed)).toHaveLength(0);
    expect(driver.suspendableView(1).suspendCalls).toBe(1);
    expect(host.list().tabs.find((tab) => tab.id === second.tab.id)).toMatchObject({
      live: false, residency: 'suspended',
    });
    expect(host.list().tabs.find((tab) => tab.id === first.tab.id)?.residency).toBe('visible');
    expect(host.list().tabs.find((tab) => tab.id === third.tab.id)?.residency).toBe('background');

    // Restoring reuses the same view (no navigation/reload) and rebalances the
    // resident set by suspending the next LRU background tab.
    expect(host.activate(second.tab.id).ok).toBe(true);
    expect(driver.suspendableView(1).resumeCalls).toBe(1);
    expect(driver.views).toHaveLength(3);
    expect(driver.suspendableView(1).loaded).toEqual(['https://b.example.test/']);
    expect(host.list().tabs.find((tab) => tab.id === second.tab.id)).toMatchObject({
      live: true, residency: 'visible',
    });
    expect(host.list().tabs.find((tab) => tab.id === first.tab.id)?.residency).toBe('suspended');
    expect(driver.suspendableView(0).suspendCalls).toBe(1);
  });

  it('records visible, background and suspended tabs in the cross-window registry and orphans them on dispose', () => {
    const registry = new BrowserTabResidencyRegistry(() => 1000);
    const lease = registry.attach('window-main');
    const { host } = makeHost({ residency: lease });
    host.setBounds(VISIBLE_BOUNDS, true);
    const first = host.create({ url: 'https://a.example.test/', activate: true });
    const second = host.create({ url: 'https://b.example.test/', activate: false });
    if (!first.ok || !second.ok) throw new Error('expected two tabs');

    const records = registry.recordsForWindow('window-main');
    expect(records).toHaveLength(2);
    expect(records.find((record) => record.tabId === first.tab.id)).toMatchObject({
      state: 'live-visible', live: true,
    });
    expect(records.find((record) => record.tabId === second.tab.id)).toMatchObject({
      state: 'live-background', live: true,
    });

    host.dispose();
    expect(registry.snapshot().windows[0].state).toBe('closed');
    for (const record of registry.recordsForWindow('window-main')) {
      expect(record).toMatchObject({ state: 'suspended', live: false, orphaned: true });
    }
  });
});

describe('BrowserHost crash recovery', () => {
  it('rebuilds the active tab at its last URL after its renderer exits', () => {
    const { host, driver, events } = makeHost();
    host.setBounds(VISIBLE_BOUNDS, true);
    const created = host.create({ url: 'https://crash.example.test/page', activate: true });
    if (!created.ok) throw new Error('expected a tab');
    const deadView = driver.view();

    deadView.emit({ type: 'crashed', reason: 'crashed', exitCode: 133 });

    expect(deadView.destroyed).toBe(true);
    expect(driver.views).toHaveLength(2);
    expect(driver.views[1].loaded).toEqual(['https://crash.example.test/page']);
    expect(host.list().tabs[0]).toMatchObject({ url: 'https://crash.example.test/page', live: true });
    expect(events.some((event) => event.type === 'failed' && event.error?.code === 133)).toBe(true);
  });

  it('keeps a crashed background tab addressable and rebuilds it on activation', () => {
    const { host, driver } = makeHost({ residentLimit: 4 });
    host.setBounds(VISIBLE_BOUNDS, true);
    const background = host.create({ url: 'https://one.example.test/', activate: false });
    const active = host.create({ url: 'https://two.example.test/', activate: true });
    if (!background.ok || !active.ok) throw new Error('expected two tabs');
    const backgroundView = driver.view(0);
    backgroundView.emit({ type: 'crashed', reason: 'oom', exitCode: 137 });

    expect(host.list().tabs.find((tab) => tab.id === background.tab.id)).toMatchObject({
      url: 'https://one.example.test/', live: false,
    });
    expect(host.activate(background.tab.id).ok).toBe(true);
    expect(driver.views.at(-1)!.loaded).toEqual(['https://one.example.test/']);
  });
});

describe('BrowserHost shell restore', () => {
  it('restores tab records lazily and rejects invalid shells or a non-empty host', () => {
    const { host, driver } = makeHost();
    const restored = host.restoreShells([
      { url: 'https://first.example.test/', title: 'First', active: true },
      { url: 'https://second.example.test/' },
      { url: 'file:///C:/secret.txt' },
    ]);
    expect(restored.ok).toBe(true);
    if (!restored.ok) return;
    expect(restored.tabs).toHaveLength(2);
    expect(restored.activeId).toBe(restored.tabs[0].id);
    expect(driver.views).toHaveLength(0);
    expect(host.list().tabs.every((tab) => !tab.live)).toBe(true);

    expect(host.restoreShells([{ url: 'https://third.example.test/' }])).toMatchObject({
      ok: false, code: 'invalid-request',
    });

    host.setBounds(VISIBLE_BOUNDS, true);
    expect(host.activate(restored.tabs[1].id).ok).toBe(true);
    expect(driver.views.at(-1)!.loaded).toEqual(['https://second.example.test/']);
  });
});

describe('BrowserHost view events', () => {
  it('prints a real PDF payload through the view', async () => {
    const { host } = makeHost();
    const created = host.create({ url: 'https://example.test/', activate: true });
    if (!created.ok) throw new Error('expected a tab');
    const result = await host.printPdf(created.tab.id);
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(Array.from(Buffer.from(result.dataBase64, 'base64'))).toEqual([0x25, 0x50, 0x44, 0x46]);
    expect(result.bytes).toBe(4);
    expect(await host.printPdf('missing')).toMatchObject({ ok: false, code: 'unknown-tab' });
  });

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