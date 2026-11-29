// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import RemoteAccessPanel from './RemoteAccessPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const STATUS = {
  active_sessions: 1, limited_sessions: 1, latest_expiry: 1_900_000_000, host: '192.168.1.20', active_connections: 2,
};
const CONNECTIONS = {
  host: '192.168.1.20',
  connections: [
    {
      connection_id: 'conn_phone', session_id: 'sess_phone', role: 'mobile-remote', role_label: '手机 / 远程',
      transport: 'websocket', address: '192.168.1.31', port: 50123, device_id: 'phone-kitchen',
      user_agent: 'Mobile Safari', connected_at: 1_899_999_000, last_seen: 1_899_999_500,
      session_label: '厨房手机', principal_kind: 'remote', client_mode: 'mobile-replayable', generation: 2, expires_at: 1_900_000_000,
    },
    {
      connection_id: 'conn_desktop', session_id: null, role: 'desktop-owner', role_label: '桌面端',
      transport: 'websocket', address: '127.0.0.1', port: 55000, device_id: null,
      user_agent: 'Atlas Desktop', connected_at: 1_899_998_000, last_seen: 1_899_999_600,
      session_label: null, principal_kind: 'owner', client_mode: null, generation: null, expires_at: null,
    },
  ],
  sessions: [
    {
      session_id: 'sess_phone', principal: { kind: 'remote', id: 'sess_phone' }, label: '厨房手机',
      created_at: 1_899_990_000, expires_at: 1_900_000_000, generation: 2, client_mode: 'mobile-replayable',
      grants_count: 2, limited: true,
    },
  ],
};

type Result = { ok: boolean; status: number; body: unknown };
type FetchCall = { url: string; method: string; body?: unknown };

function stubFetch(): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    let body: unknown;
    if (typeof init?.body === 'string') {
      try { body = JSON.parse(init.body); } catch { body = init.body; }
    }
    calls.push({ url, method, body });
    let result: Result = { ok: true, status: 200, body: {} };
    if (url.endsWith('/api/remote/status')) result = { ok: true, status: 200, body: STATUS };
    else if (url.endsWith('/api/devices')) result = { ok: true, status: 200, body: {
      self: 'self',
      devices: [{ device_id: 'phone-kitchen', display_name: '厨房手机', trusted: true, online: true, freshness: 'fresh', kind: 'phone' }],
    } };
    else if (url.endsWith('/api/remote/connections')) result = { ok: true, status: 200, body: CONNECTIONS };
    else if (url.endsWith('/api/remote/pairing/relay-token')) result = { ok: true, status: 200, body: {
      device_id: 'phone-kitchen', channel: 'phone-kitchen-live', relay_path: '/ws/relay/phone-kitchen-live?role=device', expires_at: 1_900_000_060,
    } };
    else if (url.includes('/api/remote/connections/') && url.endsWith('/disconnect')) result = { ok: true, status: 200, body: { disconnected: true } };
    else if (url.endsWith('/api/remote/hosts')) result = { ok: true, status: 200, body: {
      hosts: [{
        hostId: 'host_window1', windowId: 'window-1', label: '主窗口', pid: 4242, status: 'online',
        online: true, generation: 2, lastSeen: 1_899_999_000, heartbeatAgeSeconds: 3,
        clientMode: 'desktop-continuous', capabilities: ['runs'],
      }],
    } };
    else if (url.endsWith('/api/remote/source-servers')) result = { ok: true, status: 200, body: {
      servers: [{ serverId: 'src_assets', label: '素材库', root: 'C:/assets', kind: 'local', status: 'ready', entryCount: 12, workspaceIdentity: 'c:/assets' }],
    } };
    else if (url.includes('/api/remote/devices/') && url.endsWith('/revoke')) result = { ok: true, status: 200, body: { revoked: true } };
    else if (url.includes('/api/remote/source-servers/') && method === 'DELETE') result = { ok: true, status: 200, body: { removed: true } };
    else if (url.endsWith('/api/remote/stop')) result = { ok: true, status: 200, body: { revoked: 1 } };
    else if (url.endsWith('/api/settings/sync/compare')) result = { ok: true, status: 200, body: { changes: {} } };
    return { ok: result.ok, status: result.status, json: async () => result.body } as Response;
  }));
  return calls;
}

let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
async function flush(times = 8): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}
async function render(node: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  await act(async () => { root.render(node); await flush(); });
  return container;
}

beforeEach(() => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
});

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
  delete (document as unknown as { visibilityState?: string }).visibilityState;
});

describe('RemoteAccessPanel', () => {
  it('renders live connection address, role, device and time with a per-connection disconnect', async () => {
    const calls = stubFetch();
    const container = await render(<RemoteAccessPanel apiBaseUrl="http://atlas" onToast={() => {}} />);
    const phone = container.querySelector('[data-connection-id="conn_phone"]');
    expect(phone?.textContent).toContain('手机 / 远程');
    expect(phone?.textContent).toContain('192.168.1.31:50123');
    expect(phone?.textContent).toContain('phone-kitchen');
    expect(phone?.textContent).toContain('第 2 代');
    const desktop = container.querySelector('[data-connection-id="conn_desktop"]');
    expect(desktop?.textContent).toContain('桌面端');
    expect(desktop?.textContent).toContain('127.0.0.1:55000');

    const button = phone?.querySelector('button[aria-label="断开连接 phone-kitchen"]');
    expect(button).toBeTruthy();
    await act(async () => {
      (button as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/connections/conn_phone/disconnect', method: 'POST', body: undefined },
    ]));
  });

  it('lists temporary credentials with generation and revokes one session', async () => {
    const calls = stubFetch();
    const container = await render(<RemoteAccessPanel apiBaseUrl="http://atlas" onToast={() => {}} />);
    const text = container.textContent ?? '';
    expect(text).toContain('临时凭据');
    expect(text).toContain('厨房手机');
    expect(text).toContain('第 2 代');
    const button = container.querySelector('button[aria-label="撤销凭据 sess_phone"]');
    expect(button).toBeTruthy();
    await act(async () => {
      (button as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/stop', method: 'POST', body: { session_id: 'sess_phone' } },
    ]));
  });

  it('shows the live-connection count beside the credential count', async () => {
    stubFetch();
    const container = await render(<RemoteAccessPanel apiBaseUrl="http://atlas" onToast={() => {}} />);
    expect(container.textContent).toContain('2 个活跃连接');
  });

  it('mints a one-time relay pairing token for a trusted device', async () => {
    const calls = stubFetch();
    const container = await render(<RemoteAccessPanel apiBaseUrl="http://atlas" onToast={() => {}} />);
    const button = [...container.querySelectorAll('button')].find((item) => item.textContent === '中继配对');
    expect(button).toBeTruthy();
    await act(async () => {
      (button as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/pairing/relay-token', method: 'POST', body: { device_id: 'phone-kitchen' } },
    ]));
    expect(container.textContent).toContain('/ws/relay/phone-kitchen-live?role=device');
  });

  it('shows local host generation and source servers with guarded controls', async () => {
    const calls = stubFetch();
    const container = await render(<RemoteAccessPanel apiBaseUrl="http://atlas" onToast={() => {}} />);
    const host = container.querySelector('[data-host-id="host_window1"]');
    expect(host?.textContent).toContain('主窗口');
    expect(host?.textContent).toContain('第 2 代');
    expect(host?.textContent).toContain('在线');
    const source = container.querySelector('[data-source-id="src_assets"]');
    expect(source?.textContent).toContain('素材库');
    expect(source?.textContent).toContain('12 项');
    const remove = source?.querySelector('button[aria-label="移除 Source Server src_assets"]');
    expect(remove).toBeTruthy();
    await act(async () => {
      (remove as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/source-servers/src_assets', method: 'DELETE', body: undefined },
    ]));

    const revoke = container.querySelector('button[aria-label="撤销设备配对 phone-kitchen"]');
    expect(revoke).toBeTruthy();
    await act(async () => {
      (revoke as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/devices/phone-kitchen/revoke', method: 'POST', body: undefined },
    ]));
  });
});
