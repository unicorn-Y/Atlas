import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import McpServersPanel, { mcpOAuthSummary } from './McpServersPanel';
import type { McpOAuthStatus } from '../../services/mcpSettingsApi';

const STATUS: McpOAuthStatus = {
  server: 'remote-notes', record_key: 'mcp:remote-notes', authorized: false, pending: false,
  authorization_url: '', needs_reauth: false, expires_at: null, expires_in_seconds: null,
  has_access_token: false, has_refresh_token: false, token_type: '', scope: '', invalid_reason: '',
};

const AUTHORIZED: McpOAuthStatus = {
  ...STATUS, authorized: true, expires_in_seconds: 3_600, has_access_token: true, has_refresh_token: true,
  token_type: 'Bearer', scope: 'notes.read',
};

const PENDING: McpOAuthStatus = {
  ...STATUS, pending: true, authorization_url: 'https://auth.example.test/authorize?state=1',
};

const SERVER = { name: 'remote-notes', enabled: true, transport: 'sse', connected: false, state: 'failed', tool_count: 0, blocking_reason: 'OAuth authorization required' };

type Responder = (url: string, init?: RequestInit) => { ok: boolean; status: number; body: unknown };

function stubFetch(responder: Responder, calls: Array<{ url: string; body?: string }> = []) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, body: typeof init?.body === 'string' ? init.body : undefined });
    const result = responder(url, init);
    return { ok: result.ok, status: result.status, json: async () => result.body, text: async () => JSON.stringify(result.body) } as Response;
  }));
  return calls;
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

function buttonByText(renderer: ReactTestRenderer, label: string) {
  return renderer.root.findAllByType('button').find((button) => button.children.includes(label));
}

async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }

beforeEach(() => {
  vi.stubGlobal('window', {
    setInterval: (...args: Parameters<typeof setInterval>) => setInterval(...args),
    clearInterval: (...args: Parameters<typeof clearInterval>) => clearInterval(...args),
    setTimeout: (...args: Parameters<typeof setTimeout>) => setTimeout(...args),
    clearTimeout: (...args: Parameters<typeof clearTimeout>) => clearTimeout(...args),
    open: vi.fn(),
  });
});

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('mcpOAuthSummary', () => {
  it('names the four authorization states without exposing token material', () => {
    expect(mcpOAuthSummary(null).label).toBe('授权状态未知');
    expect(mcpOAuthSummary(STATUS)).toMatchObject({ label: '尚未授权', canAuthorize: true, canRevoke: false });
    expect(mcpOAuthSummary(AUTHORIZED)).toMatchObject({ label: 'OAuth 已授权', canAuthorize: false, canRevoke: true });
    expect(mcpOAuthSummary(PENDING)).toMatchObject({ label: '等待浏览器授权回调', canAuthorize: false, pending: true });
    expect(mcpOAuthSummary({ ...STATUS, needs_reauth: true, invalid_reason: 'refresh token expired' })).toMatchObject({ label: '需要重新授权', canAuthorize: true, canRevoke: true });
  });
});

describe('McpServersPanel OAuth', () => {
  it('shows the authorized status and offers a confirmed revoke', async () => {
    const calls = stubFetch((url) => {
      if (url.endsWith('/oauth/status')) return { ok: true, status: 200, body: AUTHORIZED };
      if (url.endsWith('/api/mcp/servers')) return { ok: true, status: 200, body: { servers: [{ name: 'remote-notes', tool_count: 0, tools: [] }] } };
      if (url.includes('/api/runtime/dependency-check')) return { ok: true, status: 200, body: { mcp_servers: [SERVER], mcp_runtime: { startup_progress: [] } } };
      return { ok: true, status: 200, body: {} };
    });
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<McpServersPanel apiBaseUrl="http://backend" />);
    });
    await settle();
    expect(textOf(renderer)).toContain('OAuth 已授权');
    expect(calls.some((call) => call.url.endsWith('/api/mcp/servers/remote-notes/oauth/status'))).toBe(true);
    const revoke = buttonByText(renderer, '撤销授权')!;
    expect(revoke).toBeTruthy();
    act(() => { revoke.props.onClick(); });
    expect(textOf(renderer)).toContain('再点一次撤销授权');
    renderer.unmount();
  });

  it('starts a PKCE flow from settings and shows the pending result link', async () => {
    vi.useFakeTimers();
    let started = false;
    let finished = false;
    const calls = stubFetch((url) => {
      if (url.endsWith('/oauth/authorize')) { started = true; return { ok: true, status: 200, body: { server: 'remote-notes', status: 'pending', authorization_url: 'https://auth.example.test/authorize?state=1', message: '请在浏览器完成授权后回到 Atlas。' } }; }
      if (url.endsWith('/oauth/status')) return { ok: true, status: 200, body: finished ? AUTHORIZED : started ? PENDING : STATUS };
      if (url.endsWith('/api/mcp/servers')) return { ok: true, status: 200, body: { servers: [{ name: 'remote-notes', tool_count: 0, tools: [] }] } };
      if (url.includes('/api/runtime/dependency-check')) return { ok: true, status: 200, body: { mcp_servers: [SERVER], mcp_runtime: { startup_progress: [] } } };
      return { ok: true, status: 200, body: {} };
    });
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<McpServersPanel apiBaseUrl="http://backend" />);
    });
    await settle();
    const start = buttonByText(renderer, '开始授权')!;
    expect(start).toBeTruthy();
    await act(async () => { start.props.onClick(); });
    await settle();
    const authorizeCall = calls.find((call) => call.url.endsWith('/api/mcp/servers/remote-notes/oauth/authorize'))!;
    expect(JSON.parse(String(authorizeCall.body))).toMatchObject({ open_browser: false });
    expect(textOf(renderer)).toContain('等待浏览器授权回调');
    expect(textOf(renderer)).toContain('重新打开授权页面');
    finished = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(1200); });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(textOf(renderer)).toContain('OAuth 已授权');
    expect(textOf(renderer)).not.toContain('重新打开授权页面');
    await act(async () => { renderer.unmount(); });
  });
});
