import { describe, expect, it, vi } from 'vitest';
import {
  BROWSER_LIVE_RELOAD_MAX_RESOURCES,
  BROWSER_LIVE_RELOAD_SCROLL_MARKER,
  LiveReloadScheduler,
  discoverLocalFileResources,
  injectLiveReloadScrollBridge,
} from './browserFileLiveReload.js';

describe('local file resource discovery', () => {
  it('finds same-directory resources and ignores remote/data URLs', () => {
    const html = `
      <link rel="stylesheet" href="styles/main.css">
      <script src="./app.js"></script>
      <img src="images/logo.png" srcset="images/logo@2x.png 2x">
      <a href="https://example.com/">Remote</a>
      <img src="data:image/png;base64,AAAA">
      <link href="#fragment">
    `;
    const discovery = discoverLocalFileResources(html, 'C:/project/index.html');
    expect(discovery.paths).toEqual(expect.arrayContaining([
      'C:/project/index.html',
      'C:/project/styles/main.css',
      'C:/project/app.js',
      'C:/project/images/logo.png',
      'C:/project/images/logo@2x.png',
    ]));
    expect(discovery.paths.some((item) => item.includes('example.com'))).toBe(false);
  });

  it('caps resources and refuses parent-directory references', () => {
    const html = Array.from({ length: 300 }, (_, index) => `<script src="file-${index}.js"></script>`).join('');
    const discovery = discoverLocalFileResources(html, '/tmp/project/index.html');
    expect(discovery.paths.length).toBe(BROWSER_LIVE_RELOAD_MAX_RESOURCES);
    expect(discovery.truncated).toBe(true);
    const parent = discoverLocalFileResources('<script src="../secret.js"></script>', '/tmp/project/index.html');
    expect(parent.paths).toEqual(['/tmp/project/index.html']);
  });
});

describe('live reload scroll bridge', () => {
  it('injects an idempotent scroll bridge before body end', () => {
    const html = '<html><body><h1>Local</h1></body></html>';
    const injected = injectLiveReloadScrollBridge(html);
    expect(injected).toContain(BROWSER_LIVE_RELOAD_SCROLL_MARKER);
    expect(injected.indexOf('</script>')).toBeLessThan(injected.indexOf('</body>'));
    expect(injectLiveReloadScrollBridge(injected)).toBe(injected);
    expect(injectLiveReloadScrollBridge('<p>fragment</p>')).toContain(BROWSER_LIVE_RELOAD_SCROLL_MARKER);
  });
});

describe('live reload scheduler', () => {
  it('debounces bursts into one reload with all changed paths', () => {
    vi.useFakeTimers();
    try {
      const reload = vi.fn();
      const scheduler = new LiveReloadScheduler({ onReload: reload });
      scheduler.notify('/tmp/a.html');
      vi.advanceTimersByTime(100);
      scheduler.notify(['/tmp/a.css', '/tmp/a.js']);
      expect(reload).not.toHaveBeenCalled();
      vi.advanceTimersByTime(299);
      expect(reload).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(reload).toHaveBeenCalledTimes(1);
      expect(reload.mock.calls[0]![0]).toEqual(['/tmp/a.html', '/tmp/a.css', '/tmp/a.js']);
      scheduler.dispose();
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not fire after dispose', () => {
    vi.useFakeTimers();
    try {
      const reload = vi.fn();
      const scheduler = new LiveReloadScheduler({ onReload: reload });
      scheduler.notify('/tmp/a.html');
      scheduler.dispose();
      vi.advanceTimersByTime(1000);
      expect(reload).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
