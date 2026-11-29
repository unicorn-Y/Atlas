import { describe, expect, it } from 'vitest';
import {
  BrowserHost,
  type BrowserHostDriver,
  type BrowserHostView,
  type BrowserHostViewEvent,
} from './browserHost.js';
import type { BrowserCdpTarget } from './browserCdpBridge.js';
import type { BrowserHostBounds } from '../shared/ipc.js';

class FakeTarget implements BrowserCdpTarget {
  attached = false;
  attachVersions: Array<string | undefined> = [];
  detachCalls = 0;
  commands: string[] = [];
  private readonly listeners = new Set<() => void>();

  attach(protocolVersion?: string): void {
    if (this.attached) throw new Error('already attached');
    this.attached = true;
    this.attachVersions.push(protocolVersion);
  }

  detach(): void {
    this.detachCalls += 1;
    this.attached = false;
    for (const listener of [...this.listeners]) listener();
  }

  isAttached(): boolean { return this.attached; }

  async sendCommand(method: string): Promise<unknown> {
    this.commands.push(method);
    switch (method) {
      case 'Accessibility.getFullAXTree':
        return {
          nodes: [
            { nodeId: 'root', ignored: false, role: { value: 'RootWebArea' }, name: { value: 'Host page' }, childIds: ['button'] },
            { nodeId: 'button', ignored: false, role: { value: 'button' }, name: { value: 'Go' }, backendDOMNodeId: 42 },
          ],
        };
      case 'Runtime.evaluate':
        return {
          result: {
            value: {
              url: 'https://host.example.test/', title: 'Host page', readyState: 'complete',
              viewportWidth: 1280, viewportHeight: 720, scrollX: 0, scrollY: 0,
            },
          },
        };
      case 'Page.getNavigationHistory':
        return { currentIndex: 0, entries: [{}] };
      case 'DOM.resolveNode':
        return { object: { objectId: 'host-object' } };
      case 'DOM.getBoxModel':
        return { model: { border: [0, 0, 100, 0, 100, 40, 0, 40] } };
      default:
        return {};
    }
  }

  on(_event: 'detach', listener: () => void): void { this.listeners.add(listener); }
  off(_event: 'detach', listener: () => void): void { this.listeners.delete(listener); }

  listenerCount(): number { return this.listeners.size; }
}

class FakeView implements BrowserHostView {
  private static nextId = 100;
  readonly webContentsId = FakeView.nextId++;
  currentUrl: string;
  destroyed = false;

  constructor(private readonly emitViewEvent: (event: BrowserHostViewEvent) => void, initialUrl: string) {
    this.currentUrl = initialUrl;
  }

  loadURL(url: string): void { this.currentUrl = url; }
  goBack(): void { /* no-op */ }
  goForward(): void { /* no-op */ }
  reload(): void { /* no-op */ }
  stop(): void { /* no-op */ }
  canGoBack(): boolean { return false; }
  canGoForward(): boolean { return false; }
  getURL(): string { return this.currentUrl; }
  setZoomFactor(): void { /* no-op */ }
  async executeJavaScript(): Promise<unknown> { return undefined; }
  async capturePage(): Promise<{ toDataURL(): string }> { return { toDataURL: () => 'data:' }; }
  findInPage(): number { return 1; }
  stopFindInPage(): void { /* no-op */ }
  openDevTools(): void { /* no-op */ }
  destroy(): void { this.destroyed = true; }

  emit(event: BrowserHostViewEvent): void { this.emitViewEvent(event); }
}

class FakeDriver implements BrowserHostDriver {
  readonly views: FakeView[] = [];
  readonly targets = new Map<FakeView, FakeTarget>();
  readonly attached = new Set<number>();

  createView(input: { tabId: string; url: string; onEvent: (event: BrowserHostViewEvent) => void }): BrowserHostView {
    const view = new FakeView(input.onEvent, input.url);
    this.views.push(view);
    this.targets.set(view, new FakeTarget());
    return view;
  }
  attachView(view: BrowserHostView): void { this.attached.add(view.webContentsId); }
  detachView(view: BrowserHostView): void { this.attached.delete(view.webContentsId); }
  setViewBounds(_view: BrowserHostView, _bounds: BrowserHostBounds): void { /* no-op */ }
  debugTarget(view: BrowserHostView): BrowserCdpTarget | null {
    return this.targets.get(view as FakeView) ?? null;
  }
  target(index = 0): FakeTarget {
    const target = this.targets.get(this.views[index]);
    if (!target) throw new Error(`no target at ${index}`);
    return target;
  }
}

function makeHost() {
  const driver = new FakeDriver();
  const host = new BrowserHost({ driver });
  return { host, driver };
}

function createTab(host: BrowserHost, url = 'https://host.example.test/') {
  const created = host.create({ url, source: 'user' });
  if (!created.ok) throw new Error(created.message);
  return created.tab.id;
}

describe('BrowserHost CDP bridge wiring', () => {
  it('attaches only the created view debugger and exposes snapshot/state through the host', async () => {
    const { host, driver } = makeHost();
    const tabId = createTab(host);
    const target = driver.target();

    const snapshot = await host.cdpSnapshot(tabId);
    expect(snapshot.ok).toBe(true);
    if (!snapshot.ok) return;
    expect(snapshot.snapshot.text).toContain('- button "Go" [ref=e1]');
    expect(target.attachVersions).toEqual(['1.3']);
    expect(target.commands).toContain('Accessibility.getFullAXTree');

    const state = await host.cdpState(tabId);
    expect(state.ok && state.state).toMatchObject({ url: 'https://host.example.test/', attached: true });
  });

  it('detaches on navigation and rejects refs from the previous document', async () => {
    const { host, driver } = makeHost();
    const tabId = createTab(host);
    const snapshot = await host.cdpSnapshot(tabId);
    const ref = snapshot.ok ? snapshot.snapshot.nodes.find((node) => node.ref)?.ref : undefined;
    expect(ref).toBe('e1');

    const navigated = host.navigate(tabId, 'https://host.example.test/next');
    expect(navigated.ok).toBe(true);
    expect(driver.target().attached).toBe(false);

    const click = await host.cdpClick(tabId, ref!);
    expect(click).toMatchObject({ ok: false, code: 'unknown-ref' });
  });

  it('detaches when the host closes the tab or the view is destroyed', async () => {
    const { host, driver } = makeHost();
    const tabId = createTab(host);
    await host.cdpAttach(tabId);
    expect(driver.target().attached).toBe(true);
    expect(driver.target().listenerCount()).toBe(1);

    host.close(tabId);
    expect(driver.target().attached).toBe(false);
    expect(driver.target().listenerCount()).toBe(0);
    expect(driver.views[0].destroyed).toBe(true);
  });

  it('rejects CDP for non-resident and unknown tabs without attaching anything', async () => {
    const { host, driver } = makeHost();
    const tabWithoutUrl = host.create({ source: 'user' });
    expect(tabWithoutUrl.ok).toBe(true);
    if (!tabWithoutUrl.ok) return;
    expect(await host.cdpSnapshot(tabWithoutUrl.tab.id)).toMatchObject({ ok: false, code: 'not-resident' });
    expect(await host.cdpSnapshot('missing-tab')).toMatchObject({ ok: false, code: 'unknown-tab' });
    expect(driver.views).toHaveLength(0);
  });
});
