// @vitest-environment happy-dom
import type { ReactElement } from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PluginUiPanel, { nextPluginUiSurfaceTabs, pluginUiSurfaceKey, type PluginUiSurface } from './PluginUiPanel';

const SURFACES: PluginUiSurface[] = [
  {
    plugin: 'demo', plugin_title: 'Demo', enabled: true, id: 'editor', title: 'Editor',
    entry: 'ui/editor.html', resourceUri: 'ui://demo/editor.html', server: 'app',
    available: true, reason: '', size: 10, url: '/api/plugins/demo/ui/editor',
    availability: 'session',
  },
  {
    plugin: 'demo', plugin_title: 'Demo', enabled: true, id: 'board', title: 'Board',
    entry: 'ui/board.html', resourceUri: 'ui://demo/board.html', server: 'app',
    available: true, reason: '', size: 10, url: '/api/plugins/demo/ui/board',
    availability: 'session',
  },
  {
    plugin: 'demo', plugin_title: 'Demo', enabled: true, id: 'settings', title: 'Settings',
    entry: 'ui/settings.html', resourceUri: 'ui://demo/settings.html', server: 'app',
    available: true, reason: '', size: 10, url: '/api/plugins/demo/ui/settings',
    availability: '',
  },
];

const flush = () => new Promise((resolve) => { setTimeout(resolve, 0); });

function render(element: ReactElement): ReactTestRenderer {
  let view!: ReactTestRenderer;
  act(() => {
    view = create(element, {
      createNodeMock: (node) => (node.type === 'iframe' ? { contentWindow: { postMessage: vi.fn() } } : null),
    });
  });
  return view;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('PluginUiPanel session tabs', () => {
  it('key helper is plugin/id', () => {
    expect(pluginUiSurfaceKey(SURFACES[0])).toBe('demo/editor');
  });

  it('accumulates session pages but replaces ordinary settings pages', () => {
    const first = nextPluginUiSurfaceTabs([], SURFACES[0], true);
    const second = nextPluginUiSurfaceTabs(first, SURFACES[1], true);
    expect(second.map((tab) => tab.key)).toEqual(['demo/editor', 'demo/board']);
    expect(nextPluginUiSurfaceTabs(second, SURFACES[2], false).map((tab) => tab.key))
      .toEqual(['demo/settings']);
  });

  it('mounts each session surface as its own plugin page instance', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/plugins/ui-surfaces')) {
        return new Response(JSON.stringify({ surfaces: SURFACES }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      const html = `<html><body><h1>${url}</h1></body></html>`;
      return new Response(html, { status: 200, headers: { 'Content-Type': 'text/html' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    const view = render(<PluginUiPanel apiBaseUrl="http://backend" sessionId="session-1" />);
    await act(async () => { await flush(); await flush(); });
    expect(view.root.findAllByType('iframe')).toHaveLength(1);

    const board = view.root.findAllByType('button').find((node) => node.props.title === 'Board');
    expect(board).toBeTruthy();
    await act(async () => {
      board!.props.onClick();
      await flush();
      await flush();
    });

    expect(view.root.findAllByType('iframe')).toHaveLength(2);
    expect(view.root.findAllByProps({ 'data-instance-id': 'demo/editor' })).toHaveLength(1);
    expect(view.root.findAllByProps({ 'data-instance-id': 'demo/board' })).toHaveLength(1);
    const tablist = view.root.findByProps({ role: 'tablist' });
    expect(tablist.findAllByType('button').length).toBeGreaterThanOrEqual(4);
  });
});
