// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ExtensionContentSync from './ExtensionContentSync';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const PREVIEW = {
  package_hash: 'p'.repeat(64),
  preview_hash: 'h'.repeat(64),
  counts: { new: 1, same: 1, conflict: 2, applying: 2 },
  items: [
    { key: 'skills:reports', category: 'skills', id: 'reports', version: '2', status: 'conflict', conflict: true, preselect: 'merge', resolution: 'merge', mergeable: true, executable: false },
    { key: 'hooks:hook-1', category: 'hooks', id: 'hook-1', version: '1', status: 'conflict', conflict: true, preselect: 'keep-local', resolution: 'keep-local', mergeable: false, executable: true },
    { key: 'custom_commands:deploy', category: 'custom_commands', id: 'deploy', version: '1', status: 'new', conflict: false, preselect: 'use-remote', resolution: 'use-remote', mergeable: true, executable: false },
    { key: 'subagents:reviewer', category: 'subagents', id: 'reviewer', version: '1', status: 'same', conflict: false, preselect: 'keep-local', resolution: 'keep-local', mergeable: true, executable: false },
  ],
};

type Call = { url: string; method: string; body: any };
let calls: Call[] = [];
let roots: Array<{ container: HTMLDivElement; root: Root }> = [];

function stubFetch(): void {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    let body: unknown;
    if (typeof init?.body === 'string') { try { body = JSON.parse(init.body); } catch { body = init.body; } }
    calls.push({ url, method: (init?.method ?? 'GET').toUpperCase(), body });
    let result: unknown = {};
    if (url.endsWith('/api/settings/sync/content/export')) {
      result = { format: 'atlas-extension-sync', version: 1, categories: {} };
    } else if (url.endsWith('/api/settings/sync/content/preview')) {
      result = PREVIEW;
    } else if (url.endsWith('/api/settings/sync/content/apply')) {
      result = { counts: { applied: 1, merged: 1, skipped: 1, conflicts: 1 } };
    }
    return { ok: true, status: 200, json: async () => result } as Response;
  }));
}

async function flush(times = 10): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}

async function render(): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  roots.push({ container, root });
  await act(async () => {
    root.render(<ExtensionContentSync apiBaseUrl="http://atlas" onToast={() => {}} />);
    await flush();
  });
  return container;
}

beforeEach(() => { calls = []; stubFetch(); });

afterEach(() => {
  for (const { container, root } of roots.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
});

describe('ExtensionContentSync', () => {
  it('exports the full content category set', async () => {
    const createObjectURL = vi.fn(() => 'blob:atlas');
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const container = await render();
    const button = [...container.querySelectorAll('button')]
      .find((item) => item.textContent?.includes('导出内容包'))!;
    await act(async () => { button.click(); await flush(); });
    const exportCall = calls.find((call) => call.url.endsWith('/content/export'));
    expect(exportCall?.body.categories).toEqual([
      'skills', 'plugins', 'custom_commands', 'mcp_servers', 'hooks', 'subagents', 'preferences',
    ]);
    expect(createObjectURL).toHaveBeenCalled();
  });

  it('previews a chosen bundle, shows conflicts, and applies with a fresh preview hash', async () => {
    const container = await render();
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const file = { text: async () => JSON.stringify({ format: 'atlas-extension-sync', version: 1 }) };
    Object.defineProperty(input, 'files', { value: [file], configurable: true });
    await act(async () => {
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
      await flush();
    });

    expect(calls.map((call) => call.url)).toContain('http://atlas/api/settings/sync/content/preview');
    const previewCall = calls.find((call) => call.url.endsWith('/content/preview'));
    expect(previewCall?.body.package).toMatchObject({ format: 'atlas-extension-sync' });
    const selects = container.querySelectorAll('select');
    expect(selects.length).toBe(2);
    const hookSelect = [...selects].find((item) => item.getAttribute('aria-label')?.includes('hooks:hook-1'))!;
    expect(hookSelect.value).toBe('keep-local');
    expect([...hookSelect.querySelectorAll('option')].map((option) => option.value))
      .toEqual(['keep-local', 'use-remote']);

    const apply = [...container.querySelectorAll('button')]
      .find((item) => item.textContent?.includes('应用所选内容'))!;
    await act(async () => { apply.click(); await flush(); });
    const previews = calls.filter((call) => call.url.endsWith('/content/preview'));
    const applied = calls.find((call) => call.url.endsWith('/content/apply'));
    expect(previews).toHaveLength(2);
    expect(applied?.body.preview_hash).toBe('h'.repeat(64));
    expect(applied?.body.resolutions['hooks:hook-1']).toBe('keep-local');
  });
});