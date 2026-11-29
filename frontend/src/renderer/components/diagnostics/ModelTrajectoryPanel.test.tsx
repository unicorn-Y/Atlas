// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ModelTrajectoryPanel from './ModelTrajectoryPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

type FetchCall = { url: string; method: string; body?: unknown };

const SETTINGS = {
  enabled: true,
  directory: 'C:/atlas/data/model-io',
  max_file_bytes: 32 * 1024 * 1024,
  max_files: 3,
  retention_days: 7,
  max_record_bytes: 256 * 1024,
  stats: { files: 1, bytes: 2048 },
};

const RECORD = {
  request_id: 'req-1',
  run_id: 'run-1',
  attempt: 1,
  started_at: '2026-11-29T10:00:00+00:00',
  duration_ms: 1200,
  status: 'ok',
  query_source: 'main',
  model: { model_id: 'deepseek-chat', provider_id: 'deepseek' },
  request: {
    messages: [{ role: 'user', content: 'hello api' }],
    message_count: 1,
    tool_names: [],
  },
  response: {
    finish_reason: 'stop',
    text: 'hello response',
    usage: { input_tokens: 3, output_tokens: 2 },
  },
  snippets: [],
  preview: true,
};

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
    let payload: unknown = {};
    if (url.endsWith('/api/diagnostics/model-trajectory/settings')) {
      payload = method === 'PUT' ? { ...SETTINGS, enabled: (body as { enabled?: boolean })?.enabled ?? true } : SETTINGS;
    } else if (url.includes('/api/diagnostics/model-trajectory?') || url.endsWith('/api/diagnostics/model-trajectory')) {
      payload = {
        records: [RECORD],
        total: 1,
        truncated: false,
        directory: SETTINGS.directory,
        enabled: true,
      };
    } else if (url.endsWith('/api/diagnostics/model-trajectory/req-1')) {
      payload = { record: RECORD };
    } else if (url.endsWith('/api/diagnostics/model-trajectory/open-folder')) {
      payload = { opened: true, path: SETTINGS.directory };
    }
    return { ok: true, status: 200, json: async () => payload } as Response;
  }));
  return calls;
}

let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
async function flush(times = 10): Promise<void> {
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
});

describe('ModelTrajectoryPanel', () => {
  it('loads settings and records, then expands one record', async () => {
    const calls = stubFetch();
    const container = await render(<ModelTrajectoryPanel apiBaseUrl="http://127.0.0.1:9" />);

    expect(container.textContent).toContain('模型调用轨迹');
    expect(container.textContent).toContain('deepseek-chat');
    expect(container.textContent).toContain('主会话');
    const toggle = container.querySelector('button[role="switch"]');
    expect(toggle?.getAttribute('aria-checked')).toBe('true');

    const expand = [...container.querySelectorAll('button')].find((button) => button.getAttribute('aria-expanded') === 'false');
    expect(expand).toBeTruthy();
    await act(async () => {
      expand?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      await flush();
    });

    expect(container.textContent).toContain('hello api');
    expect(container.textContent).toContain('hello response');
    expect(calls.some((call) => call.url.endsWith('/api/diagnostics/model-trajectory/req-1'))).toBe(true);
  });

  it('searches through the backend and opens the fixed folder', async () => {
    const calls = stubFetch();
    const container = await render(<ModelTrajectoryPanel apiBaseUrl="http://127.0.0.1:9" />);

    const input = container.querySelector('input[aria-label="搜索模型调用轨迹"]') as HTMLInputElement;
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
    await act(async () => {
      setter?.call(input, 'hello response');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
      await flush();
    });
    expect(calls.some((call) => call.url.includes('q=hello+response') || call.url.includes('q=hello%20response'))).toBe(true);

    const openButton = [...container.querySelectorAll('button')].find((button) => button.textContent?.includes('打开所在目录'));
    await act(async () => {
      openButton?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      await flush();
    });
    expect(calls.some((call) => call.url.endsWith('/api/diagnostics/model-trajectory/open-folder') && call.method === 'POST')).toBe(true);
  });

  it('keeps the toggle off when settings are disabled', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const payload = url.endsWith('/settings')
        ? { ...SETTINGS, enabled: false, stats: { files: 0, bytes: 0 } }
        : { records: [], total: 0, truncated: false, directory: SETTINGS.directory, enabled: false };
      return { ok: true, status: 200, json: async () => payload } as Response;
    }));
    const container = await render(<ModelTrajectoryPanel apiBaseUrl="http://127.0.0.1:9" />);
    const toggle = container.querySelector('button[role="switch"]');
    expect(toggle?.getAttribute('aria-checked')).toBe('false');
    expect(container.textContent).toContain('模型调用轨迹默认关闭');
  });
});
