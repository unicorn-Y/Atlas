// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AppBridge } from './appBridge';

describe('AppBridge', () => {
  afterEach(() => vi.useRealTimers());

  it('rejects foreign windows and denied methods, and dispatches granted requests', async () => {
    const send = vi.fn();
    const contentWindow = { postMessage: send };
    const frame = { contentWindow } as unknown as HTMLIFrameElement;
    const dispatch = vi.fn(async () => ({ ok: true }));
    const bridge = new AppBridge(() => frame, dispatch, { 'tools/call': true });
    const request = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'query' } };
    expect(await bridge.receive({ source: window, data: request } as unknown as MessageEvent)).toBe(false);
    expect(await bridge.receive({ source: contentWindow, data: { jsonrpc: '2.0', id: 0, method: 'ui/initialize', params: { protocolVersion: '2025-11-25' } } } as unknown as MessageEvent)).toBe(true);
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ id: 0, result: expect.objectContaining({ hostInfo: { name: 'Atlas', version: '1' } }) }), '*');
    expect(await bridge.receive({ source: contentWindow, data: { ...request, method: 'ui/message' } } as unknown as MessageEvent)).toBe(true);
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ id: 1, error: expect.objectContaining({ code: -32001 }) }), '*');
    expect(await bridge.receive({ source: contentWindow, data: request } as unknown as MessageEvent)).toBe(true);
    expect(dispatch).toHaveBeenCalledWith('tools/call', { name: 'query' });
    expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ id: 1, result: { ok: true } }), '*');
    bridge.dispose();
  });

  it('times out host calls and returns a JSON-RPC error', async () => {
    const send = vi.fn();
    const contentWindow = { postMessage: send };
    const frame = { contentWindow } as unknown as HTMLIFrameElement;
    const bridge = new AppBridge(() => frame, () => new Promise(() => undefined), { 'resources/read': true }, 10);
    void bridge.receive({ source: contentWindow, data: { jsonrpc: '2.0', id: 'slow', method: 'resources/read' } } as unknown as MessageEvent);
    await new Promise((resolve) => window.setTimeout(resolve, 20));
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ id: 'slow', error: expect.objectContaining({ code: -32000 }) }), '*');
    bridge.dispose();
  });
});
