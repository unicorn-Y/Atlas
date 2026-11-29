// @vitest-environment happy-dom
import type { ReactElement } from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import PluginUiToolCallBlock, {
  loadPluginUiSurfaces,
  matchPluginUiSurface,
  parsePluginUiToolResultMeta,
  pluginUiToolCallDecision,
  pluginUiToolResultMetaFromStep,
  resetPluginUiSurfaceCache,
  type PluginUiSurfaceSummary,
} from './PluginUiToolCallBlock';
import { pluginUiWidgetStateKey } from './PluginUiPage';

const SURFACE: PluginUiSurfaceSummary = {
  plugin: 'demo',
  plugin_title: 'Demo Plugin',
  enabled: true,
  id: 'editor',
  title: 'Editor',
  entry: 'ui/editor.html',
  resourceUri: 'ui://demo/editor.html',
  server: 'demo-server',
  available: true,
  reason: '',
  size: 24,
  url: '/api/plugins/demo/ui/editor',
  availability: 'session',
};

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

beforeEach(() => {
  resetPluginUiSurfaceCache();
  window.localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('parsePluginUiToolResultMeta', () => {
  it('reads _meta.ui.resourceUri from a result object', () => {
    expect(parsePluginUiToolResultMeta({
      _meta: { ui: { resourceUri: 'ui://demo/editor.html', showInline: true } },
    })).toEqual({ resourceUri: 'ui://demo/editor.html', showInline: true });
  });

  it('reads content blocks and JSON strings from the timeline', () => {
    const content = [{ type: 'text', text: 'ok', _meta: { ui: { resourceUri: 'ui://demo/editor.html' } } }];
    expect(parsePluginUiToolResultMeta({ content })).toEqual({ resourceUri: 'ui://demo/editor.html' });
    expect(parsePluginUiToolResultMeta(JSON.stringify({ result: { content } })))
      .toEqual({ resourceUri: 'ui://demo/editor.html' });
  });

  it('reads the ZCode-shaped display.ui metadata with plugin/server/surface', () => {
    expect(parsePluginUiToolResultMeta({
      display: {
        kind: 'mcp_tool',
        serverName: 'demo-server',
        ui: {
          pluginId: 'demo',
          resourceUri: 'ui://demo/editor.html',
          surface: 'editor',
          preferredDisplayMode: 'side',
          isError: false,
        },
      },
    })).toEqual({
      resourceUri: 'ui://demo/editor.html',
      pluginId: 'demo',
      serverName: 'demo-server',
      surface: 'editor',
      preferredDisplayMode: 'side',
      isError: false,
    });
  });

  it('rejects non-ui://, traversal and unrelated resourceUri fields', () => {
    expect(parsePluginUiToolResultMeta({ _meta: { ui: { resourceUri: 'https://example.com/x' } } })).toBeNull();
    expect(parsePluginUiToolResultMeta({ _meta: { ui: { resourceUri: 'ui://demo/../secret.html' } } })).toBeNull();
    expect(parsePluginUiToolResultMeta({ unrelated: { resourceUri: 'ui://demo/editor.html' } })).toBeNull();
  });

  it('extracts metadata from a Step output contract', () => {
    expect(pluginUiToolResultMetaFromStep({
      result: 'not json',
      output: '',
      outputContract: { presentation_meta: { ui: { resourceUri: 'ui://demo/editor.html' } } },
    })).toEqual({ resourceUri: 'ui://demo/editor.html' });
  });
});

describe('pluginUiToolCallDecision', () => {
  it('matches exact resourceUri and renders an available surface', () => {
    const meta = { resourceUri: 'ui://demo/editor.html' };
    expect(matchPluginUiSurface([SURFACE], meta)?.id).toBe('editor');
    expect(pluginUiToolCallDecision([SURFACE], meta)).toEqual({ action: 'render', surface: SURFACE });
  });

  it('matches a unique basename for manifests that declare a different host', () => {
    const surface = { ...SURFACE, resourceUri: 'ui://other/editor.html' };
    expect(matchPluginUiSurface([surface], { resourceUri: 'ui://demo/editor.html' })?.id).toBe('editor');
  });

  it('does not cross plugins when pluginId is declared', () => {
    const foreign = { ...SURFACE, plugin: 'other', resourceUri: 'ui://other/editor.html' };
    expect(matchPluginUiSurface([foreign], {
      resourceUri: 'ui://demo/editor.html', pluginId: 'demo',
    })).toBeNull();
  });

  it('reports unavailable pages and no-metadata decisions without rendering', () => {
    expect(pluginUiToolCallDecision([SURFACE], null)).toEqual({ action: 'none', reason: 'no-metadata' });
    expect(pluginUiToolCallDecision([SURFACE], { resourceUri: 'ui://demo/missing.html' }))
      .toEqual({ action: 'none', reason: 'no-surface' });
    const disabled = { ...SURFACE, available: false, reason: '插件已停用' };
    expect(pluginUiToolCallDecision([disabled], { resourceUri: SURFACE.resourceUri }))
      .toEqual({ action: 'unavailable', surface: disabled, reason: '插件已停用' });
  });
});

describe('PluginUiToolCallBlock rendering', () => {
  function stubFetch(html = '<html><body><h1>tool page</h1></body></html>') {
    return vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/plugins/ui-surfaces')) {
        return new Response(JSON.stringify({ surfaces: [SURFACE] }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/api/plugins/demo/ui/editor')) {
        return new Response(html, { status: 200, headers: { 'Content-Type': 'text/html' } });
      }
      return new Response('{}', { status: 404, headers: { 'Content-Type': 'application/json' } });
    });
  }

  it('renders the tool-result page inline in a sandboxed plugin host', async () => {
    const fetchMock = stubFetch();
    vi.stubGlobal('fetch', fetchMock);
    const view = render(<PluginUiToolCallBlock
      apiBaseUrl="http://backend"
      toolCallId="call-1"
      sessionId="session-1"
      step={{ result: JSON.stringify({ _meta: { ui: { resourceUri: 'ui://demo/editor.html' } } }) }}
    />);
    await act(async () => { await flush(); await flush(); });

    const frame = view.root.findByType('iframe');
    expect(frame.props.title).toBe('Editor');
    expect(frame.props.sandbox).toBe('allow-scripts');
    expect(frame.props.srcDoc).toContain('<h1>tool page</h1>');
    expect(view.root.findByProps({ 'data-instance-id': 'call-1' })).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/api/plugins/ui-surfaces'))).toBe(true);
  });

  it('renders nothing without plugin UI metadata', () => {
    vi.stubGlobal('fetch', stubFetch());
    const view = render(<PluginUiToolCallBlock apiBaseUrl="http://backend" step={{ result: 'plain text' }} />);
    expect(view.toJSON()).toBeNull();
  });

  it('shows the unavailable reason instead of mounting a page', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      surfaces: [{ ...SURFACE, available: false, reason: '插件已停用' }],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })));
    const view = render(<PluginUiToolCallBlock
      apiBaseUrl="http://backend"
      step={{ result: 'no page', outputContract: { presentation_meta: { ui: { resourceUri: 'ui://demo/editor.html' } } } }}
    />);
    await act(async () => { await flush(); });
    expect(view.root.findAllByType('iframe')).toHaveLength(0);
    const text = view.root.findAllByType('p').map((node) => node.children.join('')).join('\n');
    expect(text).toContain('插件已停用');
  });

  it('dedupes the shared surface list and keys widget state per instance', async () => {
    const fetchMock = stubFetch();
    vi.stubGlobal('fetch', fetchMock);
    await act(async () => {
      await loadPluginUiSurfaces('http://backend');
      await loadPluginUiSurfaces('http://backend');
      await flush();
    });
    expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith('/api/plugins/ui-surfaces'))).toHaveLength(1);
    const first = pluginUiWidgetStateKey('demo', 'editor', ['demo-server'], 'call-1');
    const second = pluginUiWidgetStateKey('demo', 'editor', ['demo-server'], 'call-2');
    expect(first).not.toBe(second);
    expect(first).toContain('instance=call-1');
  });
});
