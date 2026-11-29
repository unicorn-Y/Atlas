// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import GenUiCard, { buildGenUiExportHtml, clampGenUiHeight, copyImageDataUrl } from './GenUiCard';
import type { GenUiResolveResponse } from './genUiClient';
import { cleanup, click, mount, press } from '../primitives/testUtils';

const PATH = 'C:\\work\\.atlas\\visualize\\demo-chart.html';
const RESPONSE: GenUiResolveResponse = {
  reference: { path: PATH, title: 'Demo Chart' },
  path: PATH,
  title: 'Demo Chart',
  html: '<div id="chart">ok</div>',
  sandboxHtml: '<!doctype html><html><body><div id="chart">ok</div></body></html>',
  state: { modelContent: null, privateContent: null },
  size: 128,
  height: { default: 240, max: 10_000 },
};

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find((item) => item.getAttribute('aria-label') === label || item.title === label || item.textContent?.trim() === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found as HTMLButtonElement;
}

describe('GenUiCard', () => {
  it('loads a document and renders a sandboxed iframe with the bounded inline height', async () => {
    const loadDocument = vi.fn(async () => RESPONSE);
    const { container } = mount(<GenUiCard reference={{ path: PATH }} workspacePath="C:\\work" sessionId="s1" apiBaseUrl="http://api" loadDocument={loadDocument} />);
    await act(async () => { await Promise.resolve(); });

    expect(loadDocument).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-gen-ui-phase="ready"]')).toBeTruthy();
    expect(container.textContent).toContain('Demo Chart');
    const frame = container.querySelector('iframe');
    expect(frame?.getAttribute('sandbox')).toBe('allow-scripts allow-popups allow-downloads');
    expect(frame?.style.height).toBe('240px');
  });

  it('expands into a modal surface and collapses with Escape', async () => {
    const { container } = mount(<GenUiCard reference={{ path: PATH }} workspacePath="C:\\work" sessionId="s1" apiBaseUrl="http://api" loadDocument={async () => RESPONSE} />);
    await act(async () => { await Promise.resolve(); });

    click(button(container, '展开可视化'));
    expect(container.querySelector('[data-testid="gen-ui-backdrop"]')).toBeTruthy();
    expect(container.querySelector('[role="dialog"]')).toBeTruthy();

    press(document.body, 'Escape');
    expect(container.querySelector('[data-testid="gen-ui-backdrop"]')).toBeNull();
  });

  it('shows a retry action when the document cannot be loaded', async () => {
    let attempts = 0;
    const loadDocument = vi.fn(async () => {
      attempts += 1;
      if (attempts === 1) throw new Error('找不到可视化文件');
      return RESPONSE;
    });
    const { container } = mount(<GenUiCard reference={{ path: PATH }} workspacePath="C:\\work" sessionId="s1" apiBaseUrl="http://api" loadDocument={loadDocument} />);
    await act(async () => { await Promise.resolve(); });
    expect(container.textContent).toContain('找不到可视化文件');
    click(button(container, '重试'));
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector('[data-gen-ui-phase="ready"]')).toBeTruthy();
  });

  it('exports a standalone HTML document through a download anchor', async () => {
    const createObjectURL = vi.fn(() => 'blob:gen-ui');
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const { container } = mount(<GenUiCard reference={{ path: PATH, title: 'Demo Chart' }} workspacePath="C:\\work" sessionId="s1" apiBaseUrl="http://api" loadDocument={async () => RESPONSE} />);
    await act(async () => { await Promise.resolve(); });

    click(button(container, '导出 HTML'));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(anchorClick).toHaveBeenCalledTimes(1);
  });

  it('clamps inline heights into the 240..10000 bound', () => {
    expect(clampGenUiHeight(100)).toBe(240);
    expect(clampGenUiHeight(4200)).toBe(4200);
    expect(clampGenUiHeight(20_000)).toBe(10_000);
    expect(clampGenUiHeight(Number.NaN)).toBe(240);
  });

  it('builds an export wrapper with escaped title and the original fragment', () => {
    const html = buildGenUiExportHtml('<div>chart</div>', 'A <Chart>');
    expect(html.startsWith('<!doctype html>')).toBe(true);
    expect(html).toContain('A &lt;Chart&gt;');
    expect(html).toContain('<div>chart</div>');
  });

  it('copies a PNG data URL through the clipboard API', async () => {
    const write = vi.fn(async () => undefined);
    class FakeClipboardItem { constructor(public items: Record<string, Blob>) {} }
    Object.defineProperty(globalThis, 'ClipboardItem', { configurable: true, value: FakeClipboardItem });
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { write } });
    await copyImageDataUrl('data:image/png;base64,AAAA');
    expect(write).toHaveBeenCalledTimes(1);
    const items = (write.mock.calls[0] as unknown as [FakeClipboardItem[]])[0];
    expect(items[0].items['image/png']).toBeInstanceOf(Blob);
  });
});
