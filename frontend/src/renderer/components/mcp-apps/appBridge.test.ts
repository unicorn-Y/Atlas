// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  AppBridge,
  MCP_APP_HOST_CAPABILITIES,
  MCP_APP_MAX_MESSAGE_BYTES,
  MCP_APP_SANDBOX_ORIGIN,
} from './appBridge';

type FakeWindow = { postMessage: ReturnType<typeof vi.fn> };

function frameWith(contentWindow: FakeWindow): HTMLIFrameElement {
  return { contentWindow } as unknown as HTMLIFrameElement;
}

function message(
  contentWindow: FakeWindow,
  data: unknown,
  { origin = MCP_APP_SANDBOX_ORIGIN, source = contentWindow }: { origin?: string; source?: unknown } = {},
): MessageEvent {
  return { source, origin, data } as unknown as MessageEvent;
}

function replies(contentWindow: FakeWindow): Array<Record<string, unknown>> {
  return contentWindow.postMessage.mock.calls.map((call) => call[0] as Record<string, unknown>);
}

describe('AppBridge', () => {
  afterEach(() => vi.useRealTimers());

  it('rejects foreign windows/origins and denied methods, and dispatches granted requests', async () => {
    const send = vi.fn();
    const contentWindow = { postMessage: send };
    const frame = frameWith(contentWindow);
    const dispatch = vi.fn(async () => ({ ok: true }));
    const bridge = new AppBridge(() => frame, dispatch, { 'tools/call': true });
    const request = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'query' } };
    expect(await bridge.receive(message(contentWindow, request, { source: window }))).toBe(false);
    expect(await bridge.receive(message(contentWindow, request, { origin: 'https://evil.example' }))).toBe(false);
    expect(await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 0, method: 'ui/initialize', params: { protocolVersion: '2025-11-25' },
    }))).toBe(true);
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({
      id: 0,
      result: expect.objectContaining({
        hostInfo: { name: 'Atlas', version: '1' },
        hostCapabilities: MCP_APP_HOST_CAPABILITIES,
      }),
    }), '*');
    expect(await bridge.receive(message(contentWindow, { ...request, method: 'ui/message' }))).toBe(true);
    expect(send).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: 1, error: expect.objectContaining({ code: -32001 }) }), '*',
    );
    expect(await bridge.receive(message(contentWindow, request))).toBe(true);
    expect(dispatch).toHaveBeenCalledWith('tools/call', { name: 'query' });
    expect(replies(contentWindow).some((reply) => reply.id === 1 && reply.result !== undefined)).toBe(true);
    bridge.dispose();
  });

  it('rejects unknown methods and oversized messages with explicit JSON-RPC errors', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(() => frameWith(contentWindow), vi.fn(async () => ({})) , {});
    expect(await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 'x', method: 'tools/teleport',
    }))).toBe(true);
    expect(replies(contentWindow)[0]).toEqual({
      jsonrpc: '2.0', id: 'x', error: { code: -32601, message: 'Unknown method: tools/teleport' },
    });
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 'big', method: 'tools/list',
      params: { padding: 'x'.repeat(MCP_APP_MAX_MESSAGE_BYTES) },
    }));
    expect(replies(contentWindow).at(-1)).toEqual(expect.objectContaining({
      id: 'big', error: expect.objectContaining({ code: -32600 }),
    }));
    bridge.dispose();
  });

  it('times out host calls and returns a JSON-RPC error', async () => {
    const send = vi.fn();
    const contentWindow = { postMessage: send };
    const frame = frameWith(contentWindow);
    const bridge = new AppBridge(() => frame, () => new Promise(() => undefined), { 'resources/read': true }, 10);
    void bridge.receive(message(contentWindow, { jsonrpc: '2.0', id: 'slow', method: 'resources/read' }));
    await new Promise((resolve) => window.setTimeout(resolve, 20));
    expect(send).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'slow', error: expect.objectContaining({ code: -32000 }) }), '*',
    );
    bridge.dispose();
  });

  it('dispatches sampling, elicitation and logging setLevel requests when granted', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const dispatch = vi.fn(async (method: string) => ({ method }));
    const bridge = new AppBridge(() => frameWith(contentWindow), dispatch, {
      'sampling/createMessage': true, 'elicitation/create': true, 'logging/setLevel': true,
    });
    for (const [id, method] of [[1, 'sampling/createMessage'], [2, 'elicitation/create'], [3, 'logging/setLevel']]) {
      await bridge.receive(message(contentWindow, {
        jsonrpc: '2.0', id, method, params: { level: 'debug' },
      }));
    }
    expect(dispatch.mock.calls.map(([method]) => method)).toEqual([
      'sampling/createMessage', 'elicitation/create', 'logging/setLevel',
    ]);
    bridge.dispose();
  });

  it('accepts page notifications without reading a reply and reports them', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const onNotification = vi.fn();
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({})), {}, 10_000, undefined,
      { onNotification },
    );
    expect(await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', method: 'notifications/message',
      params: { level: 'warning', data: 'slow request' },
    }))).toBe(true);
    expect(onNotification).toHaveBeenCalledWith('notifications/message', {
      level: 'warning', data: 'slow request',
    });
    expect(contentWindow.postMessage).not.toHaveBeenCalled();
    bridge.dispose();
  });

  it('persists widget state and returns it during initialization', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const persist = vi.fn();
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({})), {}, 10_000, undefined,
      {
        initialWidgetState: { page: 1 },
        persistWidgetState: persist,
        maxMessageBytes: 128 * 1024,
      },
    );
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {},
    }));
    expect((replies(contentWindow)[0].result as { widgetState?: unknown }).widgetState).toEqual({ page: 1 });

    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 2, method: 'ui/set-widget-state', params: { widgetState: { page: 2 } },
    }));
    expect(persist).toHaveBeenCalledWith({ page: 2 });
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 3, method: 'ui/get-widget-state',
    }));
    expect(replies(contentWindow).at(-1)).toEqual({
      jsonrpc: '2.0', id: 3, result: { widgetState: { page: 2 } },
    });
    const oversized = { blob: 'x'.repeat(64 * 1024 + 1) };
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 4, method: 'ui/set-widget-state', params: { widgetState: oversized },
    }));
    expect(replies(contentWindow).at(-1)).toEqual(expect.objectContaining({
      id: 4, error: expect.objectContaining({ code: -32602 }),
    }));
    bridge.dispose();
  });

  it('tracks resource subscriptions and only forwards matching updates', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({ subscribed: true })),
      { 'resources/subscribe': true, 'resources/unsubscribe': true },
    );
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'resources/subscribe', params: { uri: 'ui://demo/notes' },
    }));
    bridge.notifyResourceUpdated('ui://demo/notes', { server: 'demo' });
    expect(replies(contentWindow).at(-1)).toEqual({
      jsonrpc: '2.0', method: 'notifications/resources/updated',
      params: { uri: 'ui://demo/notes', server: 'demo' },
    });
    const count = contentWindow.postMessage.mock.calls.length;
    bridge.notifyResourceUpdated('ui://demo/other');
    expect(contentWindow.postMessage.mock.calls).toHaveLength(count);

    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 2, method: 'resources/unsubscribe', params: { uri: 'ui://demo/notes' },
    }));
    bridge.notifyResourceUpdated('ui://demo/notes');
    expect(contentWindow.postMessage.mock.calls).toHaveLength(count + 1);
    bridge.dispose();
  });

  it('emits tool-input/tool-result around a granted tool call', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({ content: [{ type: 'text', text: 'ok' }] })),
      { 'tools/call': true },
    );
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'echo', arguments: { q: 1 } },
    }));
    const methods = replies(contentWindow)
      .filter((reply) => typeof reply.method === 'string')
      .map((reply) => reply.method);
    expect(methods).toEqual(['ui/notifications/tool-input', 'ui/notifications/tool-result']);
    bridge.dispose();
  });

  it('invokes page tools through host-issued ids and resolves the page response', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(() => frameWith(contentWindow), vi.fn(async () => ({})), {});
    const listed = bridge.requestPageTools();
    const listRequest = replies(contentWindow).at(-1) as { id: string; method: string };
    expect(listRequest.method).toBe('tools/list');
    expect(String(listRequest.id).startsWith('host:')).toBe(true);
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: listRequest.id, result: { tools: [{ name: 'page-tool' }] },
    }));
    expect(await listed).toEqual({ tools: [{ name: 'page-tool' }] });

    const called = bridge.callPageTool('page-tool', { value: 1 });
    const callRequest = replies(contentWindow).at(-1) as { id: string; method: string; params: unknown };
    expect(callRequest.method).toBe('tools/call');
    expect(callRequest.params).toEqual({ name: 'page-tool', arguments: { value: 1 } });
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: callRequest.id, result: { content: [{ type: 'text', text: 'done' }] },
    }));
    expect(await called).toEqual({ content: [{ type: 'text', text: 'done' }] });
    bridge.dispose();
  });

  it('rejects host-context changes while disposed and sends host context notifications', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(() => frameWith(contentWindow), vi.fn(async () => ({})), {});
    bridge.notifyHostContextChanged({ theme: 'dark' });
    expect(replies(contentWindow).at(-1)).toEqual({
      jsonrpc: '2.0', method: 'ui/notifications/host-context-changed',
      params: { theme: 'dark', displayMode: 'inline' },
    });
    bridge.dispose();
    bridge.notifyHostContextChanged({ theme: 'light' });
    expect(contentWindow.postMessage).toHaveBeenCalledTimes(1);
    expect(await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'ui/initialize',
    }))).toBe(false);
  });

  it('streams partial tool input and sends tool-cancelled only for real cancellations', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(() => frameWith(contentWindow), vi.fn(async () => ({})), { 'tools/call': true });
    bridge.notifyToolInputPartial({ query: 'hel' }, { toolName: 'search', chars: 9 });
    expect(replies(contentWindow).at(-1)).toEqual({
      jsonrpc: '2.0', method: 'ui/notifications/tool-input-partial',
      params: { toolInfo: { tool: { name: 'search' } }, arguments: { query: 'hel' }, chars: 9 },
    });

    const failing = new AppBridge(
      () => frameWith(contentWindow),
      vi.fn(async () => { throw new Error('provider exploded'); }),
      { 'tools/call': true },
    );
    await failing.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'echo', arguments: {} },
    }));
    let methods = replies(contentWindow).filter((reply) => typeof reply.method === 'string').map((reply) => reply.method);
    expect(methods).not.toContain('ui/notifications/tool-cancelled');
    expect(replies(contentWindow).at(-2)).toEqual(expect.objectContaining({
      method: 'ui/notifications/tool-result',
      params: expect.objectContaining({ isError: true }),
    }));
    failing.dispose();

    const cancelled = new AppBridge(
      () => frameWith(contentWindow),
      vi.fn(async () => { throw new DOMException('stopped by user', 'AbortError'); }),
      { 'tools/call': true },
    );
    await cancelled.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'echo', arguments: {} },
    }));
    methods = replies(contentWindow).filter((reply) => typeof reply.method === 'string').map((reply) => reply.method);
    expect(methods.at(-1)).toBe('ui/notifications/tool-cancelled');
    cancelled.dispose();
    bridge.dispose();
  });

  it('accepts or declines display-mode requests and reports the applied mode', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const changes = vi.fn();
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({})), {}, 10_000, undefined,
      { availableDisplayModes: ['inline', 'side'], onDisplayModeChange: changes },
    );
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'ui/request-display-mode', params: { mode: 'side' },
    }));
    expect(replies(contentWindow).at(-1)).toEqual({ jsonrpc: '2.0', id: 1, result: { mode: 'side' } });
    expect(changes).toHaveBeenCalledWith('side');
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 2, method: 'ui/request-display-mode', params: { mode: 'fullscreen' },
    }));
    expect(replies(contentWindow).at(-1)).toEqual({ jsonrpc: '2.0', id: 2, result: { mode: 'side' } });
    await bridge.receive(message(contentWindow, { jsonrpc: '2.0', id: 3, method: 'ui/initialize' }));
    expect((replies(contentWindow).at(-1)?.result as { hostContext?: { displayMode?: string } })
      .hostContext?.displayMode).toBe('side');
    bridge.dispose();
  });

  it('requests resource teardown, clears subscriptions and releases widget state', async () => {
    const contentWindow = { postMessage: vi.fn() };
    const bridge = new AppBridge(
      () => frameWith(contentWindow), vi.fn(async () => ({ subscribed: true })),
      { 'resources/subscribe': true }, 10_000, undefined, { initialWidgetState: { page: 1 } },
    );
    await bridge.receive(message(contentWindow, {
      jsonrpc: '2.0', id: 1, method: 'resources/subscribe', params: { uri: 'ui://demo/a' },
    }));
    const teardown = bridge.requestResourceTeardown('closed', 1000);
    const request = replies(contentWindow).at(-1) as { id: string; method: string; params: unknown };
    expect(request.method).toBe('ui/resource-teardown');
    expect(request.params).toEqual({ reason: 'closed' });
    await bridge.receive(message(contentWindow, { jsonrpc: '2.0', id: request.id, result: {} }));
    await teardown;
    expect(bridge.getSubscriptions()).toEqual([]);
    const before = contentWindow.postMessage.mock.calls.length;
    bridge.notifyResourceUpdated('ui://demo/a');
    expect(contentWindow.postMessage.mock.calls).toHaveLength(before);
    await bridge.receive(message(contentWindow, { jsonrpc: '2.0', id: 2, method: 'ui/initialize' }));
    expect((replies(contentWindow).at(-1)?.result as { widgetState?: unknown }).widgetState).toBeUndefined();
    bridge.dispose();
  });
});