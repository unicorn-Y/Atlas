import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import McpServersPanel, { mcpFailureSummary } from './McpServersPanel';
import { useAtlasStore } from '../../store/useAtlasStore';

type Responder = (url: string, init?: RequestInit) => { ok: boolean; status: number; body: unknown };

function stubFetch(responder: Responder) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const result = responder(String(input), init);
    return {
      ok: result.ok,
      status: result.status,
      json: async () => result.body,
      text: async () => JSON.stringify(result.body),
    } as Response;
  }));
}

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  return flatten(renderer.toJSON());
}

async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); }); }

beforeEach(() => {
  vi.stubGlobal('window', {
    setInterval: (...args: Parameters<typeof setInterval>) => setInterval(...args),
    clearInterval: (...args: Parameters<typeof clearInterval>) => clearInterval(...args),
    setTimeout: (...args: Parameters<typeof setTimeout>) => setTimeout(...args),
    clearTimeout: (...args: Parameters<typeof clearTimeout>) => clearTimeout(...args),
    open: vi.fn(),
  });
  useAtlasStore.setState({
    conversations: [{ id: 'c1', workspace: 'C:/work' } as never],
    activeConversationId: 'c1',
  });
});

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('McpServersPanel extension ecosystem', () => {
  it('localizes the expanded failure kinds', () => {
    expect(mcpFailureSummary({ failure_kind: 'server_unavailable' })).toMatchObject({ kind: 'server_unavailable', label: '服务不可用' });
    expect(mcpFailureSummary({ failure_kind: 'coding_plan_required' })).toMatchObject({ kind: 'coding_plan_required', label: '需要编码套餐' });
    expect(mcpFailureSummary({ failure_kind: 'official_origin_untrusted' })).toMatchObject({ kind: 'official_origin_untrusted', label: '官方来源不受信任' });
  });

  it('groups plugin MCP rows and shows declared-but-unloaded servers plus workspace trust', async () => {
    stubFetch((url, init) => {
      if (url.endsWith('/api/mcp/manager/servers')) return {
        ok: true, status: 200, body: {
          servers: [{
            name: 'plugin-notes', state: 'failed', failure_kind: 'server_unavailable',
            request_id: 'rpc-1', server_request_id: 'srv-9', plugin_id: 'notes-plugin', detail: 'down',
          }],
          plugin_servers: [{
            name: 'declared-only', plugin_id: 'notes-plugin', plugin_enabled: true,
            plugin_loaded: true, plugin_state: 'loaded', declared: true, state: 'declared',
            enabled: true, transport: 'unknown', tool_count: 0, tools: [],
          }],
        },
      };
      if (url.includes('/workspace-trust')) {
        if (init?.method === 'PUT') return { ok: true, status: 200, body: { workspace: 'C:/work', server_key: 'plugin-notes', trusted: true } };
        return { ok: true, status: 200, body: { workspace: 'C:/work', server_key: 'plugin-notes', trusted: false } };
      }
      if (url.endsWith('/api/mcp/servers')) return { ok: true, status: 200, body: { servers: [] } };
      if (url.includes('/api/runtime/dependency-check')) return {
        ok: true, status: 200,
        body: { mcp_servers: [{ name: 'plugin-notes', enabled: true, transport: 'stdio', connected: false, state: 'failed', tool_count: 0 }], mcp_runtime: { startup_progress: [] } },
      };
      if (url.endsWith('/oauth/status')) return {
        ok: true, status: 200,
        body: { server: 'plugin-notes', record_key: 'mcp:plugin-notes', authorized: false, pending: false, authorization_url: '', needs_reauth: false, expires_at: null, expires_in_seconds: null, has_access_token: false, has_refresh_token: false, token_type: '', scope: '', invalid_reason: '' },
      };
      return { ok: true, status: 200, body: {} };
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<McpServersPanel apiBaseUrl="http://backend" />); });
    await settle();
    await settle();

    const text = textOf(view);
    expect(text).toContain('插件 · notes-plugin');
    expect(text).toContain('服务不可用');
    expect(text).toContain('server request ID');
    expect(text).toContain('srv-9');
    expect(text).toContain('declared-only');
    expect(text).toContain('插件声明但未加载的服务');
    expect(text).toContain('工作区未信任');

    const trustButton = view.root.findByProps({ 'aria-label': '信任工作区 plugin-notes' });
    expect(trustButton).toBeTruthy();
    await act(async () => { trustButton!.props.onClick(); });
    await settle();
    expect(textOf(view)).toContain('工作区已信任');
    act(() => view.unmount());
  });
});
