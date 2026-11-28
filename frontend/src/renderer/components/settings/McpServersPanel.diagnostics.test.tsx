import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import McpServersPanel, { mcpFailureSummary } from './McpServersPanel';
import type { McpOAuthStatus } from '../../services/mcpSettingsApi';

const STATUS: McpOAuthStatus = {
  server: 'remote-notes', record_key: 'mcp:remote-notes', authorized: false, pending: false,
  authorization_url: '', needs_reauth: false, expires_at: null, expires_in_seconds: null,
  has_access_token: false, has_refresh_token: false, token_type: '', scope: '', invalid_reason: '',
};

type Responder = (url: string) => { ok: boolean; status: number; body: unknown };

function stubFetch(responder: Responder) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const result = responder(String(input));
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

async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }

function serversPayload(server: Record<string, unknown>, diagnostics: Record<string, unknown>) {
  return (url: string) => {
    if (url.endsWith('/api/mcp/manager/servers')) return { ok: true, status: 200, body: { servers: [diagnostics] } };
    if (url.endsWith('/api/mcp/servers')) return { ok: true, status: 200, body: { servers: [{ name: server.name, tool_count: 0, tools: [] }] } };
    if (url.includes('/api/runtime/dependency-check')) return { ok: true, status: 200, body: { mcp_servers: [server], mcp_runtime: { startup_progress: [] } } };
    if (url.endsWith('/oauth/status')) return { ok: true, status: 200, body: STATUS };
    return { ok: true, status: 200, body: {} };
  };
}

beforeEach(() => {
  vi.stubGlobal('window', {
    setInterval: (...args: Parameters<typeof setInterval>) => setInterval(...args),
    clearInterval: (...args: Parameters<typeof clearInterval>) => clearInterval(...args),
    setTimeout: (...args: Parameters<typeof setTimeout>) => setTimeout(...args),
    clearTimeout: (...args: Parameters<typeof clearTimeout>) => clearTimeout(...args),
    open: vi.fn(),
  });
});

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('mcpFailureSummary', () => {
  it('localizes the closed failure vocabulary and fails closed to unknown', () => {
    expect(mcpFailureSummary(null)).toBeNull();
    expect(mcpFailureSummary({ failure_kind: 'auth', request_id: ' req-42 ', detail: ' HTTP 401 ' }))
      .toMatchObject({ kind: 'auth', label: '认证失败', requestId: 'req-42', detail: 'HTTP 401' });
    expect(mcpFailureSummary({ failure_kind: 'timeout' })).toMatchObject({ kind: 'timeout', label: '连接超时' });
    expect(mcpFailureSummary({ failure_kind: 'boom' })).toMatchObject({ kind: 'unknown', label: '未知错误' });
  });
});

describe('McpServersPanel failure diagnostics', () => {
  it('shows the localized badge, request id and scrubbed detail for a failed server', async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    stubFetch(serversPayload(
      { name: 'remote-notes', enabled: true, transport: 'sse', connected: false, state: 'failed', tool_count: 0, blocking_reason: 'OAuth authorization required' },
      { name: 'remote-notes', state: 'failed', failure_kind: 'auth', request_id: 'req-42', detail: 'TransportUnauthorizedError: server rejected the credential (HTTP 401)' },
    ));
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<McpServersPanel apiBaseUrl="http://backend" />);
    });
    await settle();

    const text = textOf(renderer);
    expect(text).toContain('认证失败');
    expect(text).toContain('服务拒绝了凭据');
    expect(text).toContain('request ID');
    expect(text).toContain('req-42');
    expect(text).toContain('TransportUnauthorizedError');

    const copy = renderer.root.findAllByType('button')
      .find((button) => String(button.props['aria-label'] ?? '').includes('req-42'));
    expect(copy).toBeTruthy();
    await act(async () => { copy!.props.onClick(); });
    await settle();
    expect(writeText).toHaveBeenCalledWith('req-42');
    expect(textOf(renderer)).toContain('已复制');
    await act(async () => { renderer.unmount(); });
  });

  it('does not render diagnostics for a connected server even if stale fields are present', async () => {
    stubFetch(serversPayload(
      { name: 'local-tools', enabled: true, transport: 'stdio', connected: true, state: 'connected', tool_count: 2 },
      { name: 'local-tools', state: 'connected', failure_kind: 'auth', request_id: 'stale-1', detail: 'stale failure' },
    ));
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<McpServersPanel apiBaseUrl="http://backend" />);
    });
    await settle();

    const text = textOf(renderer);
    expect(text).toContain('已连接');
    expect(text).not.toContain('认证失败');
    expect(text).not.toContain('stale-1');
    expect(text).not.toContain('request ID');
    await act(async () => { renderer.unmount(); });
  });
});