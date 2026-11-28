// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import BrowserPanel from './BrowserPanel';

vi.mock('../../store/useAtlasStore', () => ({
  backend: { rawFileUrl: vi.fn((_root: string, path: string) => `http://127.0.0.1:8765/api/workspace/raw?path=${encodeURIComponent(path)}`) },
  useAtlasStore: (selector: (state: { runs: Record<string, unknown> }) => unknown) => selector({ runs: {} }),
}));

const props = {
  url: 'http://127.0.0.1:3000/',
  onUrl: () => undefined,
  suggestions: [] as string[],
  onPick: () => undefined,
  onToast: () => undefined,
};

function setDesktop(value: unknown): void {
  (window as unknown as { atlasDesktop?: unknown }).atlasDesktop = value;
}

function clearDesktop(): void {
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
}

afterEach(clearDesktop);

describe('BrowserPanel surface selection', () => {
  it('keeps the <webview> fallback when the preload exposes no browserHost', () => {
    setDesktop({ platform: 'win32', apiBaseUrl: 'http://127.0.0.1:8765' });
    const html = renderToStaticMarkup(<BrowserPanel {...props} />);
    expect(html).toContain('<webview');
    expect(html).not.toContain('browser-host-placeholder');
    clearDesktop();
  });

  it('uses the main-process host branch when window.atlasDesktop.browserHost is present', () => {
    setDesktop({ platform: 'win32', apiBaseUrl: 'http://127.0.0.1:8765', browserHost: {} });
    const html = renderToStaticMarkup(<BrowserPanel {...props} />);
    expect(html).toContain('data-testid="browser-host-placeholder"');
    expect(html).not.toContain('<webview');
    clearDesktop();
  });

  it('renders neither surface without the desktop API (web build stays on the Empty state)', () => {
    clearDesktop();
    const html = renderToStaticMarkup(<BrowserPanel {...props} />);
    expect(html).not.toContain('<webview');
    expect(html).not.toContain('browser-host-placeholder');
  });
});