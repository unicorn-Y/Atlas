// @vitest-environment happy-dom
import type { ReactElement } from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PluginUiPage, {
  MCP_APPS_PROTOCOL_VERSION,
  PLUGIN_UI_CONTEXT_EVENT,
  PLUGIN_UI_CSP,
  PLUGIN_UI_MAX_DOWNLOAD_BYTES,
  PLUGIN_UI_MAX_MESSAGE_BYTES,
  PLUGIN_UI_MAX_SAMPLING_TOKENS,
  PLUGIN_UI_MESSAGE_EVENT,
  PluginUiRpcError,
  collectPluginUiResourceUpdates,
  constrainPluginHtml,
  normalizePluginUiPageTool,
  normalizePluginUiModelPreferences,
  normalizeSurfaceServers,
  parsePluginUiDownload,
  parsePluginUiElicitParams,
  parsePluginUiJsonRpc,
  parsePluginUiJsonRpcResponse,
  parsePluginUiLogParams,
  parsePluginUiRequest,
  parsePluginUiSamplingParams,
  pluginUiLogLevelVisible,
  pluginUiOpenLinkTarget,
  pluginUiWidgetStateKey,
  validatePluginUiElicitContent,
} from './PluginUiPage';
import {
  MCP_APP_CONTEXT_EVENT,
  MCP_APP_MESSAGE_EVENT,
  installMcpAppBridge,
  useAtlasStore,
} from '../../store/useAtlasStore';

type FakeWindow = { postMessage: ReturnType<typeof vi.fn> };

const fakeWindow = (): FakeWindow => ({ postMessage: vi.fn() });

function render(element: ReactElement): { view: ReactTestRenderer; contentWindow: FakeWindow } {
  // react-test-renderer may create more than one node mock for a host element
  // (one per commit); share one contentWindow so the ref and the test always
  // compare the same object.
  const contentWindow = fakeWindow();
  let view!: ReactTestRenderer;
  act(() => {
    view = create(element, {
      createNodeMock: (node) => (node.type === 'iframe' ? { contentWindow } : null),
    });
  });
  return { view, contentWindow };
}

function dispatch(
  contentWindow: FakeWindow,
  data: unknown,
  { source = contentWindow, origin = 'null' }: { source?: unknown; origin?: string } = {},
): void {
  const event = new window.MessageEvent('message', {
    data,
    origin,
    source: source as unknown as MessageEventSource,
  });
  act(() => { window.dispatchEvent(event); });
}

function statusText(view: ReactTestRenderer): string {
  return view.root.findAllByType('p').map((node) => node.children.join('')).join('\n');
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('PluginUiPage rendering', () => {
  it('renders the plugin html inside a sandboxed, no-referrer iframe', () => {
    const { view } = render(<PluginUiPage title="编辑器" html="<html><body><h1>setup</h1></body></html>" />);

    const frame = view.root.findByType('iframe');
    expect(frame.props.title).toBe('编辑器');
    expect(frame.props.sandbox).toBe('allow-scripts');
    expect(frame.props.referrerPolicy).toBe('no-referrer');
    expect(frame.props.srcDoc).toContain('<h1>setup</h1>');
    expect(frame.props.srcDoc).toContain(PLUGIN_UI_CSP);
    expect(frame.props.srcDoc).toContain('Content-Security-Policy');
    expect(view.root.findByProps({ 'aria-label': '编辑器 插件页面' })).toBeTruthy();
  });

  it('reloads the document on refresh and reports close', () => {
    const onRefresh = vi.fn();
    const onClose = vi.fn();
    const { view } = render(
      <PluginUiPage title="Notes" html="<p>v1</p>" onRefresh={onRefresh} onClose={onClose} />,
    );

    const before = view.root.findByType('iframe').instance;
    act(() => { view.root.findByProps({ 'aria-label': '刷新插件页面' }).props.onClick(); });
    const after = view.root.findByType('iframe').instance;
    expect(onRefresh).toHaveBeenCalledOnce();
    expect(after).not.toBe(before);
    expect(view.root.findByType('iframe').props.srcDoc).toContain('<p>v1</p>');

    act(() => { view.root.findByProps({ 'aria-label': '关闭插件页面' }).props.onClick(); });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('labels the panel as a controlled bridge instead of read-only', () => {
    const { view } = render(<PluginUiPage title="Panel" html="<p>canvas</p>" onClose={vi.fn()} />);
    const spans = view.root.findAllByType('span').map((node) => node.children.join('')).join('|');
    const text = statusText(view);
    expect(spans).toContain('受控桥接');
    expect(text).toContain('白名单');
    expect(text).toContain('32 KiB');
    expect(view.root.findByProps({ 'aria-label': '关闭插件页面' }).props.disabled).toBe(false);
  });

  it('injects the CSP into an existing head instead of prepending a second root', () => {
    const constrained = constrainPluginHtml('<html><head><title>x</title></head><body></body></html>');
    expect(constrained).toContain('<head><meta http-equiv="Content-Security-Policy"');
    expect(constrained.startsWith('<html><head>')).toBe(true);
    expect(constrainPluginHtml('<p>bare</p>').startsWith('<meta http-equiv="Content-Security-Policy"')).toBe(true);
  });
});

describe('PluginUiPage message validation', () => {
  const valid = { type: 'atlas:message', text: 'hello' };

  it('accepts only the opaque sandbox origin', () => {
    expect(parsePluginUiRequest(valid, 'null')).toEqual(valid);
    expect(parsePluginUiRequest(valid, 'https://evil.example')).toBeNull();
    expect(parsePluginUiRequest(valid, '')).toBeNull();
  });

  it('accepts only whitelisted message types and shapes', () => {
    expect(parsePluginUiRequest(valid, 'null')).not.toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:update-context', text: 'ctx' }, 'null')).toEqual({
      type: 'atlas:update-context', text: 'ctx',
    });
    expect(parsePluginUiRequest({ type: 'atlas:call-tool', name: 'echo', args: { q: 1 } }, 'null')).toEqual({
      type: 'atlas:call-tool', name: 'echo', args: { q: 1 },
    });
    expect(parsePluginUiRequest({ type: 'atlas:exec', text: 'rm' }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:message', text: '   ' }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:message', text: 42 }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:call-tool', name: '', args: {} }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:call-tool', name: 'echo', args: [] }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:call-tool', name: 'echo', args: 'x' }, 'null')).toBeNull();
    expect(parsePluginUiRequest([valid], 'null')).toBeNull();
  });

  it('rejects oversized payloads before they reach the page boundary', () => {
    const text = 'x'.repeat(PLUGIN_UI_MAX_MESSAGE_BYTES);
    expect(parsePluginUiRequest({ type: 'atlas:message', text }, 'null')).toBeNull();
    expect(parsePluginUiRequest({ type: 'atlas:message', text: 'ok' }, 'null')).not.toBeNull();
  });

  it('ignores foreign windows and spoofed origins, and forwards valid messages', () => {
    const { view, contentWindow } = render(<PluginUiPage title="Chat" html="<p>page</p>" />);
    const received: string[] = [];
    const listener = (event: Event) => received.push((event as CustomEvent<{ text: string }>).detail.text);
    window.addEventListener(PLUGIN_UI_MESSAGE_EVENT, listener);

    dispatch(contentWindow, { type: 'atlas:message', text: 'from a foreign frame' }, { source: fakeWindow() });
    expect(received).toEqual([]);

    dispatch(contentWindow, { type: 'atlas:message', text: 'with a spoofed origin' }, { origin: 'https://evil.example' });
    expect(received).toEqual([]);

    dispatch(contentWindow, { type: 'atlas:exec', text: 'not whitelisted' });
    expect(received).toEqual([]);

    dispatch(contentWindow, { type: 'atlas:message', text: '  hello host  ' });
    expect(received).toEqual(['hello host']);
    expect(statusText(view)).toContain('插件页面「Chat」发送了一条消息');
    expect(statusText(view)).toContain('来源：');

    window.removeEventListener(PLUGIN_UI_MESSAGE_EVENT, listener);
  });

  it('forwards update-context and reports the page as the source', () => {
    const { view, contentWindow } = render(<PluginUiPage title="Notes" html="<p>page</p>" plugin="demo" surfaceId="notes" />);
    const received: Array<{ text: string; plugin?: string; surface?: string }> = [];
    const listener = (event: Event) => received.push((event as CustomEvent<{ text: string; plugin?: string; surface?: string }>).detail);
    window.addEventListener(PLUGIN_UI_CONTEXT_EVENT, listener);

    dispatch(contentWindow, { type: 'atlas:update-context', text: 'selected note: 42' });
    expect(received).toEqual([{ plugin: 'demo', surface: 'notes', title: 'Notes', text: 'selected note: 42' }]);
    expect(statusText(view)).toContain('更新了模型上下文');

    window.removeEventListener(PLUGIN_UI_CONTEXT_EVENT, listener);
  });
});

describe('PluginUiPage call-tool', () => {
  function stubBackend(plugins: unknown[], toolResult: unknown = { ok: true }) {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/plugins')) {
        return new Response(JSON.stringify({ plugins }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.endsWith('/api/mcp/apps/tools/call')) {
        return new Response(JSON.stringify({ result: toolResult }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
  }

  it('calls the plugin-bound MCP server and replies with the result', async () => {
    const fetchMock = stubBackend([{ name: 'demo', enabled: true, mcp_servers: ['demo-server'] }], { echoed: 'hi' });
    const { view, contentWindow } = render(
      <PluginUiPage title="Tool" html="<p>page</p>" plugin="demo" surfaceId="tool" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, { type: 'atlas:call-tool', id: 7, name: 'echo', args: { text: 'hi' } });
      await new Promise((resolve) => window.setTimeout(resolve, 0));
    });

    expect(fetchMock).toHaveBeenCalledWith('http://backend/api/plugins', expect.anything());
    const toolCall = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'));
    expect(toolCall).toBeTruthy();
    expect(JSON.parse(String(toolCall?.[1]?.body))).toEqual({
      server_name: 'demo-server', name: 'echo', arguments: { text: 'hi' },
    });
    expect(contentWindow.postMessage).toHaveBeenCalledWith({
      type: 'atlas:call-tool-result', id: 7, ok: true, result: { echoed: 'hi' },
    }, '*');
    expect(statusText(view)).toContain('调用了工具 echo');
  });

  it('returns an explicit error when the plugin has no MCP server binding', async () => {
    const fetchMock = stubBackend([{ name: 'demo', enabled: true, mcp_servers: [] }]);
    const { view, contentWindow } = render(
      <PluginUiPage title="Tool" html="<p>page</p>" plugin="demo" surfaceId="tool" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, { type: 'atlas:call-tool', name: 'echo', args: {} });
      await new Promise((resolve) => window.setTimeout(resolve, 0));
    });

    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'))).toBe(false);
    expect(contentWindow.postMessage).toHaveBeenCalledWith(expect.objectContaining({
      type: 'atlas:call-tool-result', ok: false, error: expect.stringContaining('未声明 MCP 服务器'),
    }), '*');
    expect(statusText(view)).toContain('未声明 MCP 服务器');
  });

  it('refuses ambiguous plugins with several MCP servers instead of guessing', async () => {
    stubBackend([{ name: 'demo', enabled: true, mcp_servers: ['one', 'two'] }]);
    const { contentWindow } = render(
      <PluginUiPage title="Tool" html="<p>page</p>" plugin="demo" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, { type: 'atlas:call-tool', name: 'echo', args: {} });
      await new Promise((resolve) => window.setTimeout(resolve, 0));
    });

    expect(contentWindow.postMessage).toHaveBeenCalledWith(expect.objectContaining({
      ok: false, error: expect.stringContaining('多个 MCP 服务器'),
    }), '*');
  });

  it('fails closed when the panel has no plugin/api binding', async () => {
    const fetchMock = stubBackend([]);
    const { contentWindow } = render(<PluginUiPage title="Tool" html="<p>page</p>" />);

    await act(async () => {
      dispatch(contentWindow, { type: 'atlas:call-tool', name: 'echo', args: {} });
      await new Promise((resolve) => window.setTimeout(resolve, 0));
    });

    expect(fetchMock).not.toHaveBeenCalled();
    expect(contentWindow.postMessage).toHaveBeenCalledWith(expect.objectContaining({
      ok: false, error: expect.stringContaining('没有绑定插件信息'),
    }), '*');
  });
});

describe('PluginUiPage MCP Apps JSON-RPC', () => {
  const flush = async (): Promise<void> => {
    await new Promise((resolve) => window.setTimeout(resolve, 0));
  };
  const jsonResponse = (body: unknown): Response => new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
  const replyFor = (contentWindow: FakeWindow, id: string | number): Record<string, unknown> | undefined => (
    contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.id === id)
  );

  function stubRpcBackend(options: {
    tools?: Record<string, unknown>;
    toolResult?: unknown;
    contents?: unknown[];
    resources?: unknown[];
    resourceTemplates?: unknown[];
  } = {}) {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/mcp/manager/servers/') && url.endsWith('/tools')) {
        const server = decodeURIComponent(url.split('/api/mcp/manager/servers/')[1].replace(/\/tools$/, ''));
        return jsonResponse({ server, tools: options.tools?.[server] ?? [] });
      }
      if (url.includes('/api/mcp/manager/servers/') && url.includes('/resources')) {
        return jsonResponse({ resources: options.resources ?? [] });
      }
      if (url.includes('/api/mcp/manager/servers/') && url.includes('/resource-templates')) {
        return jsonResponse({ resourceTemplates: options.resourceTemplates ?? [] });
      }
      if (url.endsWith('/api/mcp/apps/tools/call')) {
        return jsonResponse({ result: options.toolResult ?? { content: [] } });
      }
      if (url.endsWith('/api/mcp/resources/read')) {
        return jsonResponse({ contents: options.contents ?? [] });
      }
      return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
  }

  it('normalises string and array server bindings with bounds', () => {
    expect(normalizeSurfaceServers(' demo-server ')).toEqual(['demo-server']);
    expect(normalizeSurfaceServers(['alpha', ' alpha ', 'beta'])).toEqual(['alpha', 'beta']);
    expect(normalizeSurfaceServers(undefined)).toEqual([]);
    expect(normalizeSurfaceServers(['', 7] as unknown as string[])).toEqual([]);
    expect(normalizeSurfaceServers('s'.repeat(200))[0]).toHaveLength(128);
    expect(normalizeSurfaceServers(Array.from({ length: 12 }, (_, index) => `s${index}`))).toHaveLength(8);
  });

  it('parses JSON-RPC envelopes with the same origin and size gate', () => {
    expect(parsePluginUiJsonRpc({ jsonrpc: '2.0', id: 1, method: 'ui/initialize' }, 'null')).toEqual({
      jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {},
    });
    expect(parsePluginUiJsonRpc({ jsonrpc: '2.0', method: 'ui/size-changed', params: { height: 400 } }, 'null')).toEqual({
      jsonrpc: '2.0', method: 'ui/size-changed', params: { height: 400 },
    });
    expect(parsePluginUiJsonRpc({ jsonrpc: '2.0', id: 1, method: 'ui/initialize' }, 'https://evil.example')).toBeNull();
    expect(parsePluginUiJsonRpc({ jsonrpc: '1.0', id: 1, method: 'ui/initialize' }, 'null')).toBeNull();
    expect(parsePluginUiJsonRpc({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: [] }, 'null')).toBeNull();
    expect(parsePluginUiJsonRpc({ jsonrpc: '2.0', id: '', method: 'tools/call' }, 'null')).toBeNull();
    expect(parsePluginUiJsonRpc({
      jsonrpc: '2.0', id: 1, method: 'tools/call',
      params: { padding: 'x'.repeat(PLUGIN_UI_MAX_MESSAGE_BYTES) },
    }, 'null')).toBeNull();
  });

  it('answers ui/initialize with host info and capabilities', async () => {
    const { contentWindow } = render(
      <PluginUiPage title="App" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: { protocolVersion: '2025-06-18' },
      });
      await flush();
    });

    expect(replyFor(contentWindow, 1)).toEqual({
      jsonrpc: '2.0',
      id: 1,
      result: {
        protocolVersion: '2025-06-18',
        hostInfo: { name: 'Atlas', version: '1' },
        hostCapabilities: expect.objectContaining({
          serverTools: {},
          serverResources: { listChanged: true },
          experimental: expect.objectContaining({
            'zcode/widgetState': {},
            'zcode/resourceSubscribe': {},
          }),
        }),
        hostContext: expect.objectContaining({
          title: 'App',
          servers: ['demo-server'],
          visible: true,
          theme: expect.any(String),
          locale: expect.any(String),
          displayMode: expect.any(String),
          availableDisplayModes: expect.any(Array),
          containerDimensions: expect.any(Object),
          safeAreaInsets: expect.any(Object),
          platform: expect.any(String),
          userAgent: 'atlas',
          timeZone: expect.any(String),
        }),
      },
    });

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 2, method: 'ui/initialize' });
      await flush();
    });
    expect((replyFor(contentWindow, 2)?.result as { protocolVersion?: string }).protocolVersion)
      .toBe(MCP_APPS_PROTOCOL_VERSION);
  });

  it('lists tools from the single bound server and rejects ambiguous or missing bindings', async () => {
    const fetchMock = stubRpcBackend({
      tools: {
        'demo-server': [
          'demo-server__echo',
          'search',
          { name: 'full', description: 'Full tool', inputSchema: { type: 'object', properties: { q: { type: 'string' } } } },
        ],
      },
    });
    const { view, contentWindow } = render(
      <PluginUiPage title="Tools" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 3, method: 'tools/list', params: {} });
      await flush();
    });

    expect(fetchMock).toHaveBeenCalledWith('http://backend/api/mcp/manager/servers/demo-server/tools', expect.anything());
    expect((replyFor(contentWindow, 3)?.result as { tools?: unknown[] }).tools).toEqual([
      { name: 'echo', description: '', inputSchema: { type: 'object', properties: {} } },
      { name: 'search', description: '', inputSchema: { type: 'object', properties: {} } },
      { name: 'full', description: 'Full tool', inputSchema: { type: 'object', properties: { q: { type: 'string' } } } },
    ]);
    expect(statusText(view)).toContain('读取了 demo-server 的工具列表（3 个）');

    const ambiguous = stubRpcBackend({
      tools: { alpha: ['alpha__one'], beta: ['beta__two'] },
    });
    const multi = render(
      <PluginUiPage title="Tools" html="<p>page</p>" server={['alpha', 'beta']} apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(multi.contentWindow, { jsonrpc: '2.0', id: 4, method: 'tools/list', params: {} });
      await flush();
    });
    expect((replyFor(multi.contentWindow, 4)?.error as { message?: string }).message)
      .toContain('多个 MCP server');
    expect(ambiguous).not.toHaveBeenCalled();

    await act(async () => {
      dispatch(multi.contentWindow, { jsonrpc: '2.0', id: 5, method: 'tools/list', params: { server: 'beta' } });
      await flush();
    });
    expect(ambiguous).toHaveBeenCalledWith('http://backend/api/mcp/manager/servers/beta/tools', expect.anything());
    expect((replyFor(multi.contentWindow, 5)?.result as { tools?: Array<{ name: string }> }).tools)
      .toEqual([{ name: 'two', description: '', inputSchema: { type: 'object', properties: {} } }]);

    await act(async () => {
      dispatch(multi.contentWindow, { jsonrpc: '2.0', id: 6, method: 'tools/list', params: { server: 'gamma' } });
      await flush();
    });
    expect((replyFor(multi.contentWindow, 6)?.error as { message?: string }).message)
      .toContain('不在页面绑定列表');

    const nothing = stubRpcBackend();
    const unbound = render(<PluginUiPage title="Tools" html="<p>page</p>" apiBaseUrl="http://backend" />);
    await act(async () => {
      dispatch(unbound.contentWindow, { jsonrpc: '2.0', id: 7, method: 'tools/list', params: {} });
      await flush();
    });
    expect((replyFor(unbound.contentWindow, 7)?.error as { message?: string }).message)
      .toContain('没有声明 MCP server');
    expect(nothing).not.toHaveBeenCalled();
  });

  it('falls back to the legacy /api/tools catalog when the manager route is absent', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/mcp/manager/servers/')) {
        return new Response(JSON.stringify({ detail: 'missing' }), { status: 404 });
      }
      if (url.endsWith('/api/tools')) {
        return jsonResponse({
          tools: [
            {
              name: 'demo-server__echo',
              description: 'Echo tool',
              server: 'demo-server',
              input_schema: { type: 'object', properties: { q: { type: 'string' } } },
            },
            { name: 'other__skip', description: 'Other', server: 'other', input_schema: {} },
          ],
        });
      }
      return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
    const { contentWindow } = render(
      <PluginUiPage title="Tools" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 20, method: 'tools/list', params: {} });
      await flush();
    });

    expect(fetchMock).toHaveBeenCalledWith('http://backend/api/tools', expect.anything());
    expect((replyFor(contentWindow, 20)?.result as { tools?: unknown[] }).tools).toEqual([
      {
        name: 'echo',
        description: 'Echo tool',
        inputSchema: { type: 'object', properties: { q: { type: 'string' } } },
      },
    ]);
  });

  it('calls tools/call on the single bound server and uses the page-selected server when multi-bound', async () => {
    const fetchMock = stubRpcBackend({ toolResult: { content: [{ type: 'text', text: 'ok' }] } });
    const { contentWindow } = render(
      <PluginUiPage title="Tools" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 8, method: 'tools/call',
        params: { name: 'demo-server__echo', arguments: { text: 'hi' } },
      });
      await flush();
    });

    const toolCall = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'));
    expect(toolCall).toBeTruthy();
    expect(JSON.parse(String(toolCall?.[1]?.body))).toEqual({
      server_name: 'demo-server', name: 'echo', arguments: { text: 'hi' },
    });
    expect(replyFor(contentWindow, 8)?.result).toEqual({ content: [{ type: 'text', text: 'ok' }] });

    const multiFetch = stubRpcBackend({ toolResult: { content: [] } });
    const multi = render(
      <PluginUiPage title="Tools" html="<p>page</p>" server={['alpha', 'beta']} apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(multi.contentWindow, {
        jsonrpc: '2.0', id: 9, method: 'tools/call', params: { name: 'two', arguments: {} },
      });
      await flush();
    });
    expect((replyFor(multi.contentWindow, 9)?.error as { message?: string }).message)
      .toContain('多个 MCP server');
    expect(multiFetch.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'))).toBe(false);

    await act(async () => {
      dispatch(multi.contentWindow, {
        jsonrpc: '2.0', id: 10, method: 'tools/call',
        params: { name: 'beta__two', arguments: { q: 2 } },
      });
      await flush();
    });
    const multiCall = multiFetch.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'));
    expect(JSON.parse(String(multiCall?.[1]?.body))).toEqual({
      server_name: 'beta', name: 'two', arguments: { q: 2 },
    });

    await act(async () => {
      dispatch(multi.contentWindow, {
        jsonrpc: '2.0', id: 11, method: 'tools/call',
        params: { server: 'alpha', name: 'beta__two', arguments: {} },
      });
      await flush();
    });
    expect((replyFor(multi.contentWindow, 11)?.error as { message?: string }).message)
      .toContain('不一致');
    expect(multiFetch.mock.calls.filter(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'))).toHaveLength(1);
  });

  it('reads resources through the bound server and reports contents', async () => {
    const fetchMock = stubRpcBackend({ contents: [{ type: 'text', text: 'resource body' }] });
    const { contentWindow } = render(
      <PluginUiPage title="Resources" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 11, method: 'resources/read', params: { uri: 'ui://demo/notes' },
      });
      await flush();
    });

    const read = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/resources/read'));
    expect(JSON.parse(String(read?.[1]?.body))).toEqual({ server_name: 'demo-server', uri: 'ui://demo/notes' });
    expect(replyFor(contentWindow, 11)?.result).toEqual({ contents: [{ type: 'text', text: 'resource body' }] });
  });

  it('opens only http(s) links and rejects other protocols', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    const { contentWindow } = render(<PluginUiPage title="Links" html="<p>page</p>" />);

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 12, method: 'ui/open-link', params: { url: 'https://example.com/a?b=1' },
      });
      await flush();
    });
    expect(open).toHaveBeenCalledWith('https://example.com/a?b=1', '_blank', 'noopener');
    expect(replyFor(contentWindow, 12)?.result).toEqual({ opened: true });

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 13, method: 'ui/open-link', params: { url: 'javascript:alert(1)' },
      });
      await flush();
    });
    expect((replyFor(contentWindow, 13)?.error as { code?: number; message?: string }).code).toBe(-32602);
    expect((replyFor(contentWindow, 13)?.error as { message?: string }).message).toContain('只允许 http(s)');
    expect(open).toHaveBeenCalledTimes(1);
    expect(() => pluginUiOpenLinkTarget({ url: 'ftp://example.com' })).toThrow(PluginUiRpcError);
  });

  it('resizes the iframe from ui/size-changed within bounds', () => {
    const { view, contentWindow } = render(<PluginUiPage title="Size" html="<p>page</p>" />);

    dispatch(contentWindow, { jsonrpc: '2.0', method: 'ui/size-changed', params: { height: 900 } });
    expect(view.root.findByType('iframe').props.style).toEqual({ height: 900 });

    dispatch(contentWindow, { jsonrpc: '2.0', method: 'ui/size-changed', params: { height: 4 } });
    expect(view.root.findByType('iframe').props.style).toEqual({ height: 180 });

    dispatch(contentWindow, { jsonrpc: '2.0', method: 'ui/size-changed', params: { height: 99_999 } });
    expect(view.root.findByType('iframe').props.style).toEqual({ height: 1200 });
  });

  it('ignores foreign sources, foreign origins and oversized JSON-RPC payloads', async () => {
    const { view, contentWindow } = render(
      <PluginUiPage title="Guarded" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    dispatch(contentWindow, { jsonrpc: '2.0', id: 1, method: 'ui/initialize' }, { source: fakeWindow() });
    dispatch(contentWindow, { jsonrpc: '2.0', id: 2, method: 'ui/initialize' }, { origin: 'https://evil.example' });
    expect(contentWindow.postMessage).not.toHaveBeenCalled();

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 3, method: 'tools/list',
        params: { padding: 'x'.repeat(PLUGIN_UI_MAX_MESSAGE_BYTES) },
      });
      await flush();
    });
    expect(contentWindow.postMessage).not.toHaveBeenCalled();
    expect(statusText(view)).toContain('无效 JSON-RPC');
  });

  it('bridges ui/message content blocks into the chat event', async () => {
    const { contentWindow } = render(
      <PluginUiPage title="Chat" html="<p>page</p>" plugin="demo" surfaceId="notes" />,
    );
    const received: string[] = [];
    const listener = (event: Event) => received.push((event as CustomEvent<{ text: string }>).detail.text);
    window.addEventListener(PLUGIN_UI_MESSAGE_EVENT, listener);

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 14, method: 'ui/message',
        params: { role: 'user', content: [{ type: 'text', text: 'from JSON-RPC' }] },
      });
      await flush();
    });

    expect(received).toEqual(['from JSON-RPC']);
    expect(replyFor(contentWindow, 14)?.result).toEqual({});
    window.removeEventListener(PLUGIN_UI_MESSAGE_EVENT, listener);
  });

  it('builds bounded data-url downloads and rejects unsafe types or sizes', () => {
    const download = parsePluginUiDownload({
      contents: [{ type: 'text', text: 'hi' }],
      filename: '../notes.txt',
    });
    expect(download).toEqual({
      filename: '_notes.txt',
      href: 'data:text/plain;base64,aGk=',
      bytes: 2,
      mimeType: 'text/plain',
    });
    expect(parsePluginUiDownload({
      contents: [{ blob: 'aGk=', mimeType: 'application/json' }],
    })).toEqual({
      filename: 'plugin-download.json',
      href: 'data:application/json;base64,aGk=',
      bytes: 2,
      mimeType: 'application/json',
    });
    expect(() => parsePluginUiDownload({
      contents: [{ text: '<h1>x</h1>', mimeType: 'text/html' }],
    })).toThrow(PluginUiRpcError);
    expect(() => parsePluginUiDownload({
      contents: [{ text: 'x'.repeat(PLUGIN_UI_MAX_DOWNLOAD_BYTES + 1) }],
    })).toThrow(/上限/);
  });
});

describe('installMcpAppBridge', () => {
  it('forwards page messages to sendMessage and stores model context', () => {
    const originalSend = useAtlasStore.getState().sendMessage;
    const sendMessage = vi.fn(async () => undefined);
    useAtlasStore.setState({ sendMessage, pendingPluginContext: null });
    // Idempotent: the module-level install already ran in this environment.
    installMcpAppBridge();

    act(() => {
      window.dispatchEvent(new CustomEvent(MCP_APP_MESSAGE_EVENT, { detail: { text: '  来自插件页面  ' } }));
    });
    expect(sendMessage).toHaveBeenCalledWith('来自插件页面');

    // Existing MCP App dispatches use ContentBlock arrays, not a flat text.
    act(() => {
      window.dispatchEvent(new CustomEvent(MCP_APP_MESSAGE_EVENT, {
        detail: { role: 'user', content: [{ type: 'text', text: '来自 MCP App' }] },
      }));
    });
    expect(sendMessage).toHaveBeenCalledWith('来自 MCP App');

    act(() => {
      window.dispatchEvent(new CustomEvent(MCP_APP_CONTEXT_EVENT, {
        detail: { text: '选中的笔记：42', plugin: 'demo', surface: 'notes' },
      }));
    });
    const context = useAtlasStore.getState().pendingPluginContext;
    expect(context?.text).toBe('选中的笔记：42');
    expect(context?.plugin).toBe('demo');
    expect(context?.surface).toBe('notes');
    expect(context?.receivedAt).toEqual(expect.any(Number));

    // Oversized and empty text never reach the store.
    act(() => {
      window.dispatchEvent(new CustomEvent(MCP_APP_MESSAGE_EVENT, {
        detail: { text: 'x'.repeat(32 * 1024 + 1) },
      }));
      window.dispatchEvent(new CustomEvent(MCP_APP_MESSAGE_EVENT, { detail: { text: '   ' } }));
    });
    expect(sendMessage).toHaveBeenCalledTimes(2);

    useAtlasStore.setState({ sendMessage: originalSend, pendingPluginContext: null });
  });
});
describe('PluginUiPage advanced MCP Apps bridge', () => {
  const flush = async (): Promise<void> => {
    await new Promise((resolve) => window.setTimeout(resolve, 0));
  };
  const jsonResponse = (body: unknown): Response => new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
  const replyFor = (contentWindow: FakeWindow, id: string | number): Record<string, unknown> | undefined => (
    contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.id === id)
  );

  function stubAdvancedBackend(options: {
    sample?: unknown;
    elicit?: Record<string, unknown>;
    decide?: Record<string, unknown>;
    tools?: unknown[];
  } = {}) {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/mcp/manager/servers/') && url.endsWith('/tools')) {
        return jsonResponse({ tools: options.tools ?? [] });
      }
      if (url.endsWith('/api/mcp/apps/sample')) {
        return jsonResponse(options.sample ?? {
          role: 'assistant', content: { type: 'text', text: 'sampled' }, model: 'demo-model',
        });
      }
      if (url.endsWith('/api/mcp/apps/tools/call')) {
        return jsonResponse({ result: { content: [{ type: 'text', text: 'ok' }] } });
      }
      if (url.endsWith('/api/mcp/apps/elicit')) {
        return jsonResponse(options.elicit ?? {
          request_id: 'req-1', action: 'pending', message: '请输入项目',
        });
      }
      if (url.includes('/api/approvals/') && url.endsWith('/decide')) {
        return jsonResponse(options.decide ?? { allowed: true, outcome: 'allowed-once' });
      }
      if (url.endsWith('/api/mcp/apps/log')) {
        return jsonResponse({ logged: true });
      }
      if (url.endsWith('/api/mcp/apps/resources/subscribe')) {
        return jsonResponse({ subscribed: true });
      }
      if (url.endsWith('/api/mcp/apps/resources/unsubscribe')) {
        return jsonResponse({ unsubscribed: true });
      }
      if (url.endsWith('/api/mcp/manager/events?limit=50')) {
        return jsonResponse({ events: [] });
      }
      return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
  }

  it('validates sampling params and clamps the token budget', () => {
    const parsed = parsePluginUiSamplingParams({
      messages: [{ role: 'user', content: [{ type: 'text', text: 'hello' }] }],
      maxTokens: 999_999,
      temperature: 0.5,
      stopSequences: ['STOP'],
    });
    expect(parsed.messages).toEqual([{ role: 'user', content: 'hello' }]);
    expect(parsed.maxTokens).toBe(PLUGIN_UI_MAX_SAMPLING_TOKENS);
    expect(() => parsePluginUiSamplingParams({ messages: [{ role: 'system', content: 'x' }] })).toThrow(PluginUiRpcError);
    expect(() => parsePluginUiSamplingParams({ messages: [{ role: 'user', content: 'x' }], temperature: 9 }))
      .toThrow(PluginUiRpcError);
    expect(() => parsePluginUiSamplingParams({ messages: [] })).toThrow(PluginUiRpcError);
  });

  it('proxies sampling/createMessage through the bounded host endpoint after approval', async () => {
    const fetchMock = stubAdvancedBackend();
    const { view, contentWindow } = render(
      <PluginUiPage title="Sampler" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 30, method: 'sampling/createMessage',
        params: {
          messages: [{ role: 'user', content: 'hello' }], maxTokens: 4096, temperature: 0.2,
          modelPreferences: { hints: [{ name: 'fast-model', apiKey: 'secret' }], costPriority: 2 },
        },
      });
      await flush();
    });

    // No model request before the user explicitly allows it.
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/sample'))).toBe(false);
    const card = view.root.findByProps({ requestKey: 'sampling:demo-server:30' });
    expect(card).toBeTruthy();
    await act(async () => {
      card.props.onAllow();
      await flush();
    });

    const call = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/sample'));
    expect(call).toBeTruthy();
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({
      server_name: 'demo-server',
      messages: [{ role: 'user', content: 'hello' }],
      max_tokens: PLUGIN_UI_MAX_SAMPLING_TOKENS,
      temperature: 0.2,
      stop_sequences: [],
      model_preferences: { hints: [{ name: 'fast-model' }], costPriority: 1 },
    });
    expect(replyFor(contentWindow, 30)?.result).toEqual({
      role: 'assistant', content: { type: 'text', text: 'sampled' }, model: 'demo-model',
    });
    expect(statusText(view)).toContain('模型采样');
  });

  it('keeps elicitation pending until the user approves, then returns content', async () => {
    const fetchMock = stubAdvancedBackend();
    const { view, contentWindow } = render(
      <PluginUiPage title="Form" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 31, method: 'elicitation/create',
        params: {
          message: '请输入项目',
          requestedSchema: {
            type: 'object',
            properties: {
              project: { type: 'string', title: '项目' },
              token: { type: 'string', format: 'password' },
            },
            required: ['project'],
          },
        },
      });
      await flush();
    });

    expect(replyFor(contentWindow, 31)).toBeUndefined();
    const card = view.root.findByProps({ requestKey: 'req-1' });
    expect(card).toBeTruthy();
    const field = view.root.findByProps({ 'aria-label': '表单字段 项目' });
    act(() => {
      field.props.onChange({ currentTarget: { value: 'atlas' } });
    });

    await act(async () => {
      card.props.onAllow();
      await flush();
    });

    const decide = fetchMock.mock.calls.find(([input]) => String(input).includes('/api/approvals/req-1/decide'));
    expect(JSON.parse(String(decide?.[1]?.body))).toEqual({ decision: 'allow_once' });
    expect(replyFor(contentWindow, 31)?.result).toEqual({
      action: 'accept',
      content: { project: 'atlas' },
    });
    expect(statusText(view)).toContain('表单已由用户确认');
  });

  it('fails closed when a required elicitation field is empty and declines on reject', async () => {
    const fetchMock = stubAdvancedBackend();
    const first = render(
      <PluginUiPage title="Form" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(first.contentWindow, {
        jsonrpc: '2.0', id: 32, method: 'elicitation/create',
        params: {
          message: '需要项目名',
          requestedSchema: { type: 'object', properties: { project: { type: 'string' } }, required: ['project'] },
        },
      });
      await flush();
    });
    await act(async () => {
      first.view.root.findByProps({ requestKey: 'req-1' }).props.onAllow();
      await flush();
    });
    expect(replyFor(first.contentWindow, 32)).toBeUndefined();
    expect(statusText(first.view)).toContain('必填');
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes('/decide'))).toBe(false);

    await act(async () => {
      first.view.root.findByProps({ requestKey: 'req-1' }).props.onReject();
      await flush();
    });
    expect(JSON.parse(String(fetchMock.mock.calls.find(([input]) => String(input).includes('/decide'))?.[1]?.body)))
      .toEqual({ decision: 'deny' });
    expect(replyFor(first.contentWindow, 32)?.result).toEqual({ action: 'decline' });
  });

  it('returns decline immediately when the backend policy rejects the form', async () => {
    stubAdvancedBackend({ elicit: { request_id: 'req-2', action: 'declined', message: 'no' } });
    const { contentWindow } = render(
      <PluginUiPage title="Form" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 33, method: 'elicitation/create',
        params: {
          message: '需要项目名',
          requestedSchema: { type: 'object', properties: { project: { type: 'string' } } },
        },
      });
      await flush();
    });
    expect(replyFor(contentWindow, 33)?.result).toEqual({ action: 'decline' });
  });

  it('validates elicitation schemas and answered values without echoing secrets', () => {
    const schema = parsePluginUiElicitParams({
      message: 'Pick',
      requestedSchema: {
        type: 'object',
        properties: {
          project: { type: 'string', pattern: '^[a-z]+$' },
          count: { type: 'integer', minimum: 1, maximum: 5 },
          mode: { enum: ['fast', 'slow'] },
          secret: { type: 'string', format: 'password' },
        },
        required: ['project', 'count'],
      },
    });
    expect(schema.fields.map((field) => [field.name, field.kind, field.secret])).toEqual([
      ['project', 'string', false], ['count', 'integer', false],
      ['mode', 'enum', false], ['secret', 'string', true],
    ]);
    expect(validatePluginUiElicitContent(schema, {
      project: 'atlas', count: '3', mode: 'fast', secret: 'top-secret',
    })).toEqual({ project: 'atlas', count: 3, mode: 'fast', secret: 'top-secret' });
    expect(() => validatePluginUiElicitContent(schema, { project: 'Atlas', count: 3 })).toThrow(/格式/);
    expect(() => validatePluginUiElicitContent(schema, { project: 'atlas', count: 9 })).toThrow(/最大值/);
    expect(() => validatePluginUiElicitContent(schema, { project: 'atlas' })).toThrow(/必填/);
    const thrown = (() => {
      try { validatePluginUiElicitContent(schema, { project: 'atlas', count: 3, mode: 'other' }); } catch (error) {
        return error instanceof Error ? error.message : String(error);
      }
      return '';
    })();
    expect(thrown).not.toContain('top-secret');
    expect(() => parsePluginUiElicitParams({
      message: 'x', requestedSchema: { type: 'object', properties: { bad: { type: 'array' } } },
    })).toThrow(PluginUiRpcError);
  });

  it('applies logging/setLevel and forwards only visible notifications', async () => {
    const fetchMock = stubAdvancedBackend();
    const { view, contentWindow } = render(
      <PluginUiPage title="Logs" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 40, method: 'logging/setLevel', params: { level: 'warning' } });
      await flush();
    });
    expect(replyFor(contentWindow, 40)?.result).toEqual({});
    expect(statusText(view)).toContain('日志级别设为 warning');

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', method: 'notifications/message', params: { level: 'info', data: { message: 'hidden' } },
      });
      await flush();
    });
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/log'))).toBe(false);

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', method: 'notifications/message',
        params: { level: 'warning', logger: 'page', data: { message: 'visible', count: 2 } },
      });
      await flush();
    });
    const logCall = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/log'));
    expect(JSON.parse(String(logCall?.[1]?.body))).toEqual({
      server_name: 'demo-server', level: 'warning', logger: 'page', message: 'visible',
      data: { message: 'visible', count: 2 },
    });
    expect(pluginUiLogLevelVisible('warning', 'warning')).toBe(true);
    expect(pluginUiLogLevelVisible('debug', 'warning')).toBe(false);
    expect(() => parsePluginUiLogParams({ level: 'chatty', data: 'x' })).toThrow(PluginUiRpcError);
  });

  it('persists widgetState per surface and restores it for the next mount', async () => {
    const key = pluginUiWidgetStateKey('demo', 'notes', ['demo-server']);
    window.localStorage.removeItem(key);
    const props = {
      title: 'Widget', html: '<p>page</p>', plugin: 'demo', surfaceId: 'notes', server: 'demo-server',
    };
    const first = render(<PluginUiPage {...props} />);
    await act(async () => {
      dispatch(first.contentWindow, {
        jsonrpc: '2.0', id: 50, method: 'ui/set-widget-state', params: { widgetState: { scroll: 42 } },
      });
      await flush();
    });
    expect(replyFor(first.contentWindow, 50)?.result).toEqual({ widgetState: { scroll: 42 } });
    expect(window.localStorage.getItem(key)).toBe('{"scroll":42}');
    await act(async () => {
      dispatch(first.contentWindow, { jsonrpc: '2.0', id: 51, method: 'ui/get-widget-state' });
      await flush();
    });
    expect(replyFor(first.contentWindow, 51)?.result).toEqual({ widgetState: { scroll: 42 } });

    const second = render(<PluginUiPage {...props} />);
    await act(async () => {
      dispatch(second.contentWindow, { jsonrpc: '2.0', id: 52, method: 'ui/initialize', params: {} });
      await flush();
    });
    expect((replyFor(second.contentWindow, 52)?.result as { widgetState?: unknown }).widgetState)
      .toEqual({ scroll: 42 });
    window.localStorage.removeItem(key);
  });

  it('subscribes, unsubscribes and forwards matching resource updates', async () => {
    const fetchMock = stubAdvancedBackend();
    const { view, contentWindow } = render(
      <PluginUiPage title="Resources" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 60, method: 'resources/subscribe', params: { uri: 'ui://demo/notes' },
      });
      await flush();
    });
    const subscribe = fetchMock.mock.calls.find(([input]) => String(input).endsWith('/api/mcp/apps/resources/subscribe'));
    expect(JSON.parse(String(subscribe?.[1]?.body))).toEqual({
      server_name: 'demo-server', uri: 'ui://demo/notes',
    });
    expect(replyFor(contentWindow, 60)?.result).toEqual({ subscribed: true });
    expect(statusText(view)).toContain('订阅了资源');

    const seen = new Set<string>();
    const subscriptions = [{ server: 'demo-server', uri: 'ui://demo/notes' }];
    const events = [
      { event_id: 'e1', server: 'demo-server', uri: 'ui://demo/notes', kind: 'resource_changed' },
      { event_id: 'e2', server: 'demo-server', uri: 'ui://demo/other', kind: 'resource_changed' },
      { event_id: 'e1', server: 'demo-server', uri: 'ui://demo/notes', kind: 'resource_changed' },
    ];
    expect(collectPluginUiResourceUpdates(events, subscriptions, seen)).toEqual([
      { server: 'demo-server', uri: 'ui://demo/notes', eventId: 'e1' },
    ]);
    expect(collectPluginUiResourceUpdates(events, subscriptions, seen)).toEqual([]);

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 61, method: 'resources/unsubscribe', params: { uri: 'ui://demo/notes' },
      });
      await flush();
    });
    expect(replyFor(contentWindow, 61)?.result).toEqual({ unsubscribed: true });
  });

  it('sends host context and tool lifecycle notifications', async () => {
    const fetchMock = stubAdvancedBackend();
    const { contentWindow } = render(
      <PluginUiPage title="Lifecycle" html="<p>page</p>" plugin="demo" surfaceId="life" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', method: 'ui/notifications/initialized' });
      await flush();
    });
    const context = contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.method === 'ui/notifications/host-context-changed');
    expect(context?.params).toMatchObject({
      plugin: 'demo', surfaceId: 'life', title: 'Lifecycle', servers: ['demo-server'],
    });
    // Initialization asks the page for its registered tools.
    const listRequest = contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.method === 'tools/list');
    expect(String(listRequest?.id).startsWith('host:')).toBe(true);

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 70, method: 'tools/call', params: { name: 'echo', arguments: { q: 1 } },
      });
      await flush();
    });
    const methods = contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .filter((message) => typeof message.method === 'string' && String(message.method).startsWith('ui/notifications/tool-'))
      .map((message) => message.method);
    expect(methods).toEqual(['ui/notifications/tool-input', 'ui/notifications/tool-result']);
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/tools/call'))).toBe(true);
  });

  it('registers page tools hidden until approved and accepts host-dispatched responses', async () => {
    const { view, contentWindow } = render(
      <PluginUiPage title="PageTools" html="<p>page</p>" server="demo-server" declaredTools={['declared']} />,
    );
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', method: 'ui/register-tool',
        params: { name: 'secret-tool', description: 'Hidden by default', inputSchema: { type: 'object' } },
      });
      await flush();
    });
    expect(view.root.findByProps({ 'aria-label': '页面注册工具' })).toBeTruthy();
    const checkbox = view.root.findByProps({ 'aria-label': '批准页面工具 secret-tool' });
    expect(checkbox.props.checked).toBe(false);
    act(() => { checkbox.props.onChange({ currentTarget: { checked: true } }); });
    expect(view.root.findByProps({ 'aria-label': '批准页面工具 secret-tool' }).props.checked).toBe(true);

    const prompt = vi.fn(() => '{}');
    Object.defineProperty(window, 'prompt', { value: prompt, configurable: true });
    await act(async () => {
      view.root.findByProps({ 'aria-label': '调用页面工具 secret-tool' }).props.onClick();
      await flush();
    });
    const hostCall = contentWindow.postMessage.mock.calls
      .map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.method === 'tools/call' && String(message.id).startsWith('host:'));
    expect(hostCall).toBeTruthy();
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: String(hostCall?.id), result: { content: [{ type: 'text', text: 'page done' }] },
      });
      await flush();
    });
    expect(statusText(view)).toContain('宿主调用了页面工具 secret-tool');
    Reflect.deleteProperty(window, 'prompt');

    expect(normalizePluginUiPageTool({ name: 'x', input_schema: { type: 'object' } })).toMatchObject({
      name: 'x', approved: false, inputSchema: { type: 'object' },
    });
    expect(parsePluginUiJsonRpcResponse(
      { jsonrpc: '2.0', id: 'host:1', result: {} }, 'https://evil.example',
    )).toBeNull();
    expect(parsePluginUiJsonRpcResponse(
      { jsonrpc: '2.0', id: 'host:1', result: {} }, 'null',
    )).toEqual({ id: 'host:1', result: {} });
  });

  it('rejects advanced requests from foreign sources/origins and oversized payloads', async () => {
    const fetchMock = stubAdvancedBackend();
    const { contentWindow } = render(
      <PluginUiPage title="Guarded" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 80, method: 'sampling/createMessage', params: { messages: [{ role: 'user', content: 'x' }] },
      }, { source: fakeWindow() });
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 81, method: 'elicitation/create', params: { message: 'x', requestedSchema: { type: 'object', properties: {} } },
      }, { origin: 'https://evil.example' });
      await flush();
    });
    expect(contentWindow.postMessage).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();

    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 82, method: 'sampling/createMessage',
        params: { messages: [{ role: 'user', content: 'x'.repeat(PLUGIN_UI_MAX_MESSAGE_BYTES) }] },
      });
      await flush();
    });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(contentWindow.postMessage).not.toHaveBeenCalled();
  });

  it('rejects sampling without any model request and sanitizes model preferences', async () => {
    const fetchMock = stubAdvancedBackend();
    const { view, contentWindow } = render(
      <PluginUiPage title="Sampler" html="<p>page</p>" server="demo-server" apiBaseUrl="http://backend" />,
    );
    await act(async () => {
      dispatch(contentWindow, {
        jsonrpc: '2.0', id: 90, method: 'sampling/createMessage',
        params: {
          messages: [{ role: 'user', content: 'secret prompt' }],
          modelPreferences: { hints: [{ name: 'fast-model', apiKey: 'should-not-leak' }], speedPriority: 3 },
        },
      });
      await flush();
    });
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/sample'))).toBe(false);
    expect(normalizePluginUiModelPreferences({
      hints: [{ name: 'fast-model', apiKey: 'secret' }], speedPriority: 3, endpoint: 'https://evil',
    })).toEqual({ hints: [{ name: 'fast-model' }], speedPriority: 1 });

    await act(async () => {
      view.root.findByProps({ requestKey: 'sampling:demo-server:90' }).props.onReject();
      await flush();
    });
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/sample'))).toBe(false);
    expect(replyFor(contentWindow, 90)?.error).toEqual(expect.objectContaining({ code: -32000 }));
  });

  it('applies accepted display modes and declines unsupported modes', async () => {
    const { view, contentWindow } = render(<PluginUiPage title="Mode" html="<p>page</p>" />);
    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 91, method: 'ui/request-display-mode', params: { mode: 'side' } });
      await flush();
    });
    expect(replyFor(contentWindow, 91)?.result).toEqual({ mode: 'side' });
    expect(view.root.findByProps({ 'data-display-mode': 'side' })).toBeTruthy();
    expect(view.root.findByType('iframe').props.style).toEqual({ height: 640 });

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 92, method: 'ui/request-display-mode', params: { mode: 'fullscreen' } });
      await flush();
    });
    expect(replyFor(contentWindow, 92)?.result).toEqual({ mode: 'fullscreen' });
    expect(view.root.findByProps({ 'data-display-mode': 'fullscreen' })).toBeTruthy();
    expect(view.root.findByType('iframe').props.style).toEqual({ height: '100%' });

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 93, method: 'ui/request-display-mode', params: { mode: 'pip' } });
      await flush();
    });
    expect(replyFor(contentWindow, 93)?.result).toEqual({ mode: 'fullscreen' });
  });

  it('forwards only same-session partial input and real cancellations, and tears down resources', async () => {
    const fetchMock = stubAdvancedBackend();
    useAtlasStore.setState({ runs: [] });
    const props = {
      title: 'Live', html: '<p>page</p>', plugin: 'demo', surfaceId: 'live',
      server: 'demo-server', sessionId: 'conv-1', apiBaseUrl: 'http://backend',
    };
    const { view, contentWindow } = render(<PluginUiPage {...props} />);
    await act(async () => {
      useAtlasStore.setState({ runs: [{
        id: 'run-1', conversationId: 'conv-1', title: 'r', status: 'running', phase: 'execution',
        startedAt: '', updatedAt: '', lastEventSequence: 1, events: [{
          id: 'evt-1', runId: 'run-1', sequence: 1, type: 'tool.preparing', timestamp: '',
          data: { name: 'demo-server__echo', preview: '{"query":"hel', chars: 14, attempt: 1, index: 0 },
        }],
      }] });
      await flush();
    });
    const partial = contentWindow.postMessage.mock.calls.map((call) => call[0] as Record<string, unknown>)
      .find((message) => message.method === 'ui/notifications/tool-input-partial');
    expect(partial?.params).toMatchObject({ arguments: { query: 'hel' } });

    await act(async () => {
      useAtlasStore.setState({ runs: [{
        id: 'run-1', conversationId: 'conv-1', title: 'r', status: 'cancelled', phase: 'execution',
        startedAt: '', updatedAt: '', lastEventSequence: 2, events: [
          { id: 'evt-2', runId: 'run-1', sequence: 2, type: 'run.cancelled', timestamp: '', data: { reason: 'user stop' } },
        ],
      }] });
      await flush();
    });
    expect(contentWindow.postMessage.mock.calls.some((call) => (call[0] as Record<string, unknown>).method === 'ui/notifications/tool-cancelled')).toBe(true);

    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 94, method: 'resources/subscribe', params: { uri: 'ui://demo/notes' } });
      await flush();
    });
    await act(async () => {
      dispatch(contentWindow, { jsonrpc: '2.0', id: 95, method: 'ui/resource-teardown', params: { reason: 'closing' } });
      await flush();
    });
    expect(replyFor(contentWindow, 95)?.result).toEqual({});
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/mcp/apps/resources/unsubscribe'))).toBe(true);
    expect(statusText(view)).toContain('已释放资源');
    act(() => { view.unmount(); });
    useAtlasStore.setState({ runs: [] });
  });
});
