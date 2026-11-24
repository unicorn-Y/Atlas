import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ExtensionCatalogPanel from './ExtensionCatalogPanel';

const mocks = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('../../services/api', () => ({ api: mocks.api }));

afterEach(() => { vi.clearAllMocks(); });

describe('extension catalog version area', () => {
  it('mounts the visible version panel for discovered plugins through the backend routes only', async () => {
    mocks.api.mockImplementation(async (_base: string, path: string) => {
      if (path === '/api/plugins') return { plugins: [{ name: 'demo-plugin', display_name: 'Demo Plugin', description: 'demo', version: '1.0.0', source: 'npm', loaded: true, enabled: true }] };
      if (path === '/api/skills') return { skills: [] };
      if (path === '/api/skills/market/installed') return { skills: [] };
      if (path === '/api/skills/market/sources') return { sources: [] };
      if (path === '/api/extension-packages') return { sources: [] };
      throw new Error(`unexpected path ${path}`);
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<ExtensionCatalogPanel apiBaseUrl="http://backend" />); });

    const text = JSON.stringify(view.toJSON());
    expect(text).toContain('Demo Plugin');
    expect(text).toContain('版本 1.0.0');
    expect(text).toContain('当前版本');
    expect(text).toContain('检查升级');
    expect(view.root.findByProps({ 'aria-label': 'demo-plugin 插件版本' })).toBeDefined();
    expect(mocks.api.mock.calls.every(([, path]) => String(path).startsWith('/api/'))).toBe(true);
    act(() => view.unmount());
  });
});