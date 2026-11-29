// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import BrowserPanel from './BrowserPanel';
import { saveWorkspaceTabs } from './browser/workspaceTabs';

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

beforeEach(() => localStorage.clear());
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

describe('BrowserPanel workspace tab ownership', () => {
  it('restores the active tab saved for the current workspace instead of the global URL', () => {
    setDesktop({ platform: 'win32', apiBaseUrl: 'http://127.0.0.1:8765' });
    saveWorkspaceTabs('C:\\Projects\\Alpha', [
      { id: 0, initialUrl: 'https://alpha.example.test/one', url: 'https://alpha.example.test/one', address: 'https://alpha.example.test/one', title: 'Alpha one', zoom: 1, lastActivatedAt: 2 },
      { id: 1, initialUrl: 'https://alpha.example.test/two', url: 'https://alpha.example.test/two', address: 'https://alpha.example.test/two', title: 'Alpha two', zoom: 1, lastActivatedAt: 1 },
    ], 1);

    const html = renderToStaticMarkup(
      <BrowserPanel {...props} url="https://global-other-project.example.test/" workspace={'C:\\Projects\\Alpha'} />,
    );
    expect(html).toContain('value="https://alpha.example.test/two"');
    expect(html).not.toContain('global-other-project.example.test');
  });

  it('does not leak one workspace tab list into another', () => {
    setDesktop({ platform: 'win32', apiBaseUrl: 'http://127.0.0.1:8765' });
    saveWorkspaceTabs('C:\\Projects\\Alpha', [
      { id: 0, initialUrl: 'https://alpha.example.test/', url: 'https://alpha.example.test/', address: 'https://alpha.example.test/', title: 'Alpha', zoom: 1, lastActivatedAt: 1 },
    ], 0);

    const html = renderToStaticMarkup(
      <BrowserPanel {...props} url="https://beta.example.test/" workspace={'C:\\Projects\\Beta'} />,
    );
    expect(html).toContain('value="https://beta.example.test/"');
    expect(html).not.toContain('alpha.example.test');
  });
});