// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import MobileRemotePairingWizard from './MobileRemotePairingWizard';

vi.mock('qrcode', () => ({
  default: { toDataURL: vi.fn(async () => 'data:image/png;base64,qr') },
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

type FetchCall = { url: string; method: string; body?: unknown };

const TICKET = {
  pairing_id: 'pair_1',
  device_label: '厨房手机',
  status: 'waiting' as const,
  created_at: 1_900_000_000,
  expires_at: 1_900_000_120,
  session_ttl_seconds: 28_800,
  client_mode: 'mobile-replayable',
  claimed_at: null,
  session_id: 'sess_enroll',
  claimed_device_id: null,
  client_address: null,
  attachment_id: null,
  token: 'one_time_token_123',
  url: 'http://192.168.1.20:8765/remote/#token=one_time_token_123',
  host: '192.168.1.20',
};

function stubFetch(): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    let body: unknown;
    if (typeof init?.body === 'string') body = JSON.parse(init.body);
    calls.push({ url, method, body });
    let result: unknown = {};
    if (url.endsWith('/api/remote/pairing/wizard') && method === 'GET') result = { pairings: [] };
    else if (url.endsWith('/api/remote/pairing/wizard') && method === 'POST') result = TICKET;
    else if (url.endsWith('/api/remote/pairing/wizard/pair_1') && method === 'GET') {
      result = { ...TICKET, token: undefined, url: undefined, status: 'claimed', claimed_at: 1_900_000_030, session_id: 'sess_long', claimed_device_id: 'phone-kitchen' };
    }
    return { ok: true, status: 200, json: async () => result } as Response;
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
function button(container: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...container.querySelectorAll('button')].find((item) => item.textContent === text) as HTMLButtonElement | undefined;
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
});

describe('MobileRemotePairingWizard', () => {
  it('creates a labeled one-time ticket with QR, token and expiry, then observes the claim', async () => {
    const calls = stubFetch();
    const container = await render(<MobileRemotePairingWizard apiBaseUrl="http://atlas" onToast={() => {}} attachmentId="att_shared" />);
    expect(container.textContent).toContain('手机配对向导');

    const label = container.querySelector('input[aria-label="设备名称"]') as HTMLInputElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
      setter?.call(label, '厨房手机');
      label.dispatchEvent(new Event('input', { bubbles: true }));
      await flush();
    });
    const generate = button(container, '生成配对二维码');
    expect(generate).toBeTruthy();
    await act(async () => {
      generate?.click();
      await flush(12);
    });
    expect(calls).toEqual(expect.arrayContaining([
      {
        url: 'http://atlas/api/remote/pairing/wizard',
        method: 'POST',
        body: { device_label: '厨房手机', ttl_seconds: 120, session_ttl_seconds: 28800, attachment_id: 'att_shared' },
      },
    ]));
    expect(container.textContent).toContain('one_time_token_123');
    expect(container.querySelector('img[alt="手机扫描配对二维码"]')).toBeTruthy();
    expect(container.textContent).toContain('剩余');

    const refresh = button(container, '刷新配对状态');
    await act(async () => {
      refresh?.click();
      await flush(12);
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/pairing/wizard/pair_1', method: 'GET', body: undefined },
    ]));
    expect(container.textContent).toContain('已配对');
  });
});
