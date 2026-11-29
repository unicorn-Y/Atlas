// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import PreinstalledToolsPanel, { type PreinstalledSnapshot } from './PreinstalledToolsPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const SNAPSHOT: PreinstalledSnapshot = {
  root: 'C:\\AtlasData\\tools\\preinstalled',
  generated_at: '2026-11-29T01:00:00+00:00',
  auto_install_enabled: false,
  total_bytes: 12 * 1024 * 1024,
  agent_path: { entries: [], path: '' },
  operations: [],
  tools: [
    {
      name: 'demo', display_name: 'Demo Tool', description: 'A managed demo runtime.',
      target_version: '1.0.0', installed_version: null, status: 'not-installed',
      upgrade_available: false, supported: true, disk_bytes: 0, path_entries: [],
      executable: null, error: null,
    },
  ],
};

type Result = { ok: boolean; status: number; body: unknown };
type FetchCall = { url: string; method: string };

function stubFetch(responder: (url: string, method: string) => Result): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    calls.push({ url, method });
    const result = responder(url, method);
    return {
      ok: result.ok,
      status: result.status,
      json: async () => result.body,
    } as Response;
  }));
  return calls;
}

function defaultResponder(url: string, method: string): Result {
  if (url.endsWith('/api/tools/preinstalled') && method === 'GET') {
    return { ok: true, status: 200, body: SNAPSHOT };
  }
  if (url.endsWith('/api/tools/preinstalled/settings')) {
    return { ok: true, status: 200, body: SNAPSHOT };
  }
  if (url.endsWith('/api/tools/preinstalled/demo/install')) {
    return {
      ok: true, status: 202,
      body: { operation: { operation_id: 'op-1', tool: 'demo', action: 'install', state: 'queued', phase: 'queued', message: '已排队', downloaded_bytes: 0, total_bytes: null, percent: null, started_at: '2026-11-29T01:00:00+00:00', updated_at: '2026-11-29T01:00:00+00:00', finished_at: null, error: null } },
    };
  }
  return { ok: true, status: 200, body: SNAPSHOT };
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
  await act(async () => {
    root.render(node);
    await flush();
  });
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
});

describe('preinstalled tools settings panel', () => {
  it('loads tool state, shows disk usage and starts an install without blocking', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<PreinstalledToolsPanel apiBaseUrl="http://127.0.0.1:8765" />);

    expect(container.textContent).toContain('预装工具');
    expect(container.textContent).toContain('Demo Tool');
    expect(container.textContent).toContain('未安装');
    expect(container.textContent).toContain('1.0.0');
    expect(container.textContent).toContain('12.0 MB');
    expect(container.textContent).toContain('自动预装缺失工具');

    const install = container.querySelector<HTMLButtonElement>('button[aria-label="安装 Demo Tool"]');
    expect(install).not.toBeNull();
    await act(async () => {
      install!.click();
      await flush(10);
    });

    expect(calls.some((call) => call.method === 'POST'
      && call.url.endsWith('/api/tools/preinstalled/demo/install'))).toBe(true);
  });

  it('persists the auto preinstall switch', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<PreinstalledToolsPanel apiBaseUrl="http://127.0.0.1:8765" />);
    const toggle = container.querySelector<HTMLInputElement>('input[aria-label="自动预装缺失工具"]');
    expect(toggle).not.toBeNull();
    await act(async () => {
      toggle!.click();
      await flush(8);
    });
    expect(calls.some((call) => call.method === 'PUT'
      && call.url.endsWith('/api/tools/preinstalled/settings'))).toBe(true);
  });
});
