import { describe, expect, it } from 'vitest';
import {
  BrowserCdpBridge,
  normalizeCdpSnapshotOptions,
  normalizeCdpViewport,
  type BrowserCdpTarget,
} from './browserCdpBridge.js';

interface CommandRecord { method: string; params?: Record<string, unknown> }

class FakeTarget implements BrowserCdpTarget {
  attached = false;
  attachVersions: Array<string | undefined> = [];
  detachCalls = 0;
  commands: CommandRecord[] = [];
  axNodes: unknown[] = [];
  page = {
    url: 'https://example.test/page', title: 'Example page', readyState: 'complete',
    viewportWidth: 1280, viewportHeight: 720, scrollX: 12, scrollY: 34,
  };
  history: { currentIndex: number; entries: unknown[] } = { currentIndex: 1, entries: [{}, {}, {}] };
  boxModel: number[] | null = [10, 20, 110, 20, 110, 60, 10, 60];
  attachError: Error | null = null;
  private readonly detachListeners = new Set<() => void>();

  attach(protocolVersion?: string): void {
    if (this.attachError) throw this.attachError;
    if (this.attached) throw new Error('already attached');
    this.attached = true;
    this.attachVersions.push(protocolVersion);
  }

  detach(): void {
    this.detachCalls += 1;
    this.attached = false;
    for (const listener of [...this.detachListeners]) listener();
  }

  isAttached(): boolean { return this.attached; }

  async sendCommand(method: string, params?: Record<string, unknown>): Promise<unknown> {
    this.commands.push({ method, params });
    switch (method) {
      case 'Accessibility.getFullAXTree':
        return { nodes: this.axNodes };
      case 'Runtime.evaluate': {
        const expression = typeof params?.expression === 'string' ? params.expression : '';
        return { result: { value: expression.includes('readyState') ? this.page : { url: this.page.url, title: this.page.title } } };
      }
      case 'DOM.resolveNode':
        return { object: { objectId: 'object-1' } };
      case 'DOM.getBoxModel':
        if (!this.boxModel) throw new Error('element has no box model');
        return { model: { border: this.boxModel } };
      case 'Page.getNavigationHistory':
        return this.history;
      default:
        return {};
    }
  }

  on(_event: 'detach', listener: () => void): void { this.detachListeners.add(listener); }
  off(_event: 'detach', listener: () => void): void { this.detachListeners.delete(listener); }

  emitDetach(): void {
    this.attached = false;
    for (const listener of [...this.detachListeners]) listener();
  }

  command(method: string): CommandRecord | undefined {
    return this.commands.find((entry) => entry.method === method);
  }

  commandsOf(method: string): CommandRecord[] {
    return this.commands.filter((entry) => entry.method === method);
  }

  listenerCount(): number { return this.detachListeners.size; }
}

const AX_NODES = [
  {
    nodeId: '1', ignored: false, role: { value: 'RootWebArea' }, name: { value: 'Example page' },
    childIds: ['2', '3', '4', '5'], backendDOMNodeId: 10,
  },
  { nodeId: '2', ignored: false, role: { value: 'heading' }, name: { value: 'Welcome' }, backendDOMNodeId: 11 },
  {
    nodeId: '3', ignored: false, role: { value: 'button' }, name: { value: 'Submit' }, backendDOMNodeId: 12,
    properties: [{ name: 'disabled', value: { type: 'boolean', value: false } }],
  },
  {
    nodeId: '4', ignored: false, role: { value: 'textbox' }, name: { value: 'Email' },
    value: { value: 'old@example.test' }, backendDOMNodeId: 13,
  },
  { nodeId: '5', ignored: true, role: { value: 'generic' }, name: { value: 'hidden helper' }, childIds: [] },
];

function makeBridge() {
  const target = new FakeTarget();
  target.axNodes = AX_NODES;
  const bridge = new BrowserCdpBridge();
  bridge.registerTab('tab', target);
  return { bridge, target };
}

async function snapshotBridge(bridge: BrowserCdpBridge) {
  const result = await bridge.snapshot('tab');
  if (!result.ok) throw new Error(`snapshot failed: ${result.message}`);
  return result.snapshot;
}

describe('BrowserCdpBridge attach/detach', () => {
  it('attaches lazily to the tab debugger with protocol 1.3 and reuses the session', async () => {
    const { bridge, target } = makeBridge();
    const first = await bridge.attach('tab');
    expect(first).toMatchObject({ ok: true, attached: true, alreadyAttached: false });
    expect(target.attachVersions).toEqual(['1.3']);

    const second = await bridge.attach('tab');
    expect(second).toMatchObject({ ok: true, alreadyAttached: true });
    expect(target.attachVersions).toHaveLength(1);

    await bridge.detach('tab');
    expect(target.attached).toBe(false);
    expect(target.detachCalls).toBe(1);
  });

  it('reports attach failures instead of leaking raw errors', async () => {
    const { bridge, target } = makeBridge();
    target.attachError = new Error('Another debugger is already attached');
    const result = await bridge.attach('tab');
    expect(result).toMatchObject({ ok: false, code: 'cdp-attach-failed' });
    if (!result.ok) expect(result.message).toContain('Another debugger');
  });

  it('treats unknown tabs as cdp-unavailable and releases the detach listener', async () => {
    const { bridge, target } = makeBridge();
    expect(target.listenerCount()).toBe(1);
    const missing = await bridge.snapshot('missing');
    expect(missing).toMatchObject({ ok: false, code: 'cdp-unavailable' });
    bridge.releaseTab('tab');
    expect(target.listenerCount()).toBe(0);
    expect(target.attached).toBe(false);
  });
});

describe('BrowserCdpBridge accessibility snapshot', () => {
  it('returns URL/title and a bounded ARIA tree with stable refs', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);

    expect(snapshot.url).toBe('https://example.test/page');
    expect(snapshot.title).toBe('Example page');
    expect(snapshot.truncated).toBe(false);
    expect(snapshot.refCount).toBe(4);
    expect(snapshot.text).toContain('URL: https://example.test/page');
    expect(snapshot.text).toContain('- button "Submit" [ref=e3]');
    expect(snapshot.text).not.toContain('hidden helper');

    const button = snapshot.nodes.find((node) => node.role === 'button');
    expect(button).toMatchObject({ ref: 'e3', depth: 1, name: 'Submit' });
    const textbox = snapshot.nodes.find((node) => node.role === 'textbox');
    expect(textbox).toMatchObject({ ref: 'e4', value: 'old@example.test' });

    expect(target.attached).toBe(true);
    expect(target.command('Accessibility.enable')).toBeDefined();
    expect(target.command('Accessibility.getFullAXTree')).toBeDefined();
  });

  it('honours maxNodes and reports truncation', async () => {
    const { bridge, target } = makeBridge();
    const nodes: Array<Record<string, unknown>> = [
      { nodeId: 'root', ignored: false, role: { value: 'RootWebArea' }, name: { value: 'Root' }, childIds: [] as string[] },
    ];
    for (let index = 0; index < 20; index += 1) {
      nodes.push({ nodeId: `n${index}`, ignored: false, role: { value: 'button' }, name: { value: `Button ${index}` }, backendDOMNodeId: 100 + index });
      (nodes[0].childIds as string[]).push(`n${index}`);
    }
    target.axNodes = nodes;
    const result = await bridge.snapshot('tab', { maxNodes: 5 });
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.snapshot.nodes).toHaveLength(5);
    expect(result.snapshot.truncated).toBe(true);
    expect(normalizeCdpSnapshotOptions({ maxNodes: 99_999 }).maxNodes).toBe(2_000);
  });

  it('includes ignored nodes only when explicitly requested', async () => {
    const { bridge, target } = makeBridge();
    target.axNodes = [
      { nodeId: '1', ignored: false, role: { value: 'RootWebArea' }, childIds: ['2'] },
      { nodeId: '2', ignored: true, role: { value: 'button' }, name: { value: 'Hidden button' }, backendDOMNodeId: 7 },
    ];
    const withoutHidden = await snapshotBridge(bridge);
    expect(withoutHidden.nodes.map((node) => node.name)).not.toContain('Hidden button');
    const withHidden = await bridge.snapshot('tab', { includeHidden: true });
    expect(withHidden.ok && withHidden.snapshot.nodes.map((node) => node.name)).toContain('Hidden button');
  });
});

describe('BrowserCdpBridge interactions', () => {
  it('clicks a ref through DOM.resolveNode and trusted mouse input', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);
    const button = snapshot.nodes.find((node) => node.role === 'button');
    expect(button?.ref).toBe('e3');

    const result = await bridge.click('tab', button!.ref!);
    expect(result).toMatchObject({ ok: true, action: 'click', ref: 'e3' });

    const resolve = target.command('DOM.resolveNode');
    expect(resolve?.params).toMatchObject({ backendNodeId: 12 });
    const mouseEvents = target.commandsOf('Input.dispatchMouseEvent');
    expect(mouseEvents.map((entry) => entry.params?.type)).toEqual(['mouseMoved', 'mousePressed', 'mouseReleased']);
    expect(mouseEvents[1].params).toMatchObject({ x: 60, y: 40, button: 'left', clickCount: 1 });
    expect(target.command('Runtime.releaseObject')?.params).toMatchObject({ objectId: 'object-1' });
  });

  it('falls back to a DOM click when an element has no layout box', async () => {
    const { bridge, target } = makeBridge();
    target.boxModel = null;
    const snapshot = await snapshotBridge(bridge);
    const button = snapshot.nodes.find((node) => node.role === 'button');
    const result = await bridge.click('tab', button!.ref!);
    expect(result.ok).toBe(true);
    const calls = target.commandsOf('Runtime.callFunctionOn');
    expect(calls.some((entry) => String(entry.params?.functionDeclaration).includes('.click()'))).toBe(true);
  });

  it('focuses/selects the ref element and inserts text, optionally pressing Enter', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);
    const textbox = snapshot.nodes.find((node) => node.role === 'textbox');
    expect(textbox?.ref).toBe('e4');

    const result = await bridge.type('tab', textbox!.ref!, 'new@example.test', { submit: true });
    expect(result).toMatchObject({ ok: true, action: 'type', ref: 'e4', textLength: 'new@example.test'.length });

    const focusCall = target.command('Runtime.callFunctionOn');
    expect(focusCall?.params?.functionDeclaration).toContain('select');
    expect(target.command('Input.insertText')?.params).toMatchObject({ text: 'new@example.test' });
    const keyEvents = target.commandsOf('Input.dispatchKeyEvent');
    expect(keyEvents.map((entry) => entry.params?.type)).toEqual(['keyDown', 'keyUp']);
    expect(keyEvents[0].params).toMatchObject({ key: 'Enter', windowsVirtualKeyCode: 13 });
  });

  it('rejects oversized text and invalid refs before touching the debugger', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);
    const before = target.commands.length;
    const oversized = await bridge.type('tab', snapshot.nodes[0].ref!, 'x'.repeat(10_001));
    expect(oversized).toMatchObject({ ok: false, code: 'invalid-request' });
    const invalidRef = await bridge.click('tab', 'javascript:alert(1)');
    expect(invalidRef).toMatchObject({ ok: false, code: 'invalid-request' });
    expect(target.commands.length).toBe(before);
  });
});

describe('BrowserCdpBridge viewport and page state', () => {
  it('applies and clears a bounded Emulation override', async () => {
    const { bridge, target } = makeBridge();
    const applied = await bridge.setViewport('tab', 390, 844);
    expect(applied).toMatchObject({ ok: true, viewport: { width: 390, height: 844 } });
    expect(target.command('Emulation.setDeviceMetricsOverride')?.params).toMatchObject({
      width: 390, height: 844, deviceScaleFactor: 1, mobile: false,
    });

    const reset = await bridge.resetViewport('tab');
    expect(reset).toMatchObject({ ok: true, viewport: null });
    expect(target.command('Emulation.clearDeviceMetricsOverride')).toBeDefined();

    const tooSmall = await bridge.setViewport('tab', 10, 10);
    expect(tooSmall).toMatchObject({ ok: false, code: 'invalid-viewport' });
    expect(normalizeCdpViewport(390.4, 844.6)).toEqual({ width: 390, height: 845 });
    expect(normalizeCdpViewport(Number.NaN, 844)).toBeNull();
  });

  it('reads page state including history and the active viewport', async () => {
    const { bridge } = makeBridge();
    await bridge.setViewport('tab', 1024, 768);
    const result = await bridge.state('tab');
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.state).toMatchObject({
      url: 'https://example.test/page',
      title: 'Example page',
      readyState: 'complete',
      loading: false,
      canGoBack: true,
      canGoForward: true,
      viewportWidth: 1280,
      viewportHeight: 720,
      scrollX: 12,
      scrollY: 34,
      attached: true,
      viewport: { width: 1024, height: 768 },
    });
  });
});

describe('BrowserCdpBridge navigation invalidation', () => {
  it('detaches on navigation and rejects refs from the old document', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);
    const button = snapshot.nodes.find((node) => node.role === 'button');
    expect(target.attached).toBe(true);

    bridge.noteNavigation('tab');
    expect(target.attached).toBe(false);
    const stale = await bridge.click('tab', button!.ref!);
    expect(stale).toMatchObject({ ok: false, code: 'unknown-ref' });

    // The bridge re-attaches lazily for the next snapshot on the new document.
    await snapshotBridge(bridge);
    expect(target.attached).toBe(true);
    expect(target.attachVersions).toEqual(['1.3', '1.3']);
  });

  it('clears refs when the debugger detaches outside our control', async () => {
    const { bridge, target } = makeBridge();
    const snapshot = await snapshotBridge(bridge);
    const button = snapshot.nodes.find((node) => node.role === 'button');
    target.emitDetach();
    expect(target.attached).toBe(false);
    const stale = await bridge.click('tab', button!.ref!);
    expect(stale).toMatchObject({ ok: false, code: 'unknown-ref' });
  });
});
