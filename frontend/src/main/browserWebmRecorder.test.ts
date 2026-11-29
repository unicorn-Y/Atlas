import { describe, expect, it, vi } from 'vitest';
import {
  BROWSER_WEBM_MAX_DURATION_MS,
  BrowserWebmRecorder,
  buildBrowserWebmRecorderScript,
  normalizeBrowserWebmSettings,
  type BrowserWebmRecorderWindow,
} from './browserWebmRecorder.js';

class FakeRecorderWindow implements BrowserWebmRecorderWindow {
  loaded: string[] = [];
  destroyed = false;
  scripts: string[] = [];
  result: { dataUrl: string; bytes: number; mimeType: string } | null = null;
  stopResolver: ((value: unknown) => void) | null = null;

  async loadURL(url: string): Promise<void> { this.loaded.push(url); }
  executeJavaScript<T = unknown>(code: string): Promise<T> {
    this.scripts.push(code);
    if (code.startsWith('(() => { window.__atlasWebmRecording')) {
      this.stopResolver?.({});
      return Promise.resolve(true as T);
    }
    if (!this.result) {
      return new Promise<T>((resolve) => { this.stopResolver = resolve as (value: unknown) => void; });
    }
    return Promise.resolve(this.result as T);
  }
  destroy(): void { this.destroyed = true; }
  isDestroyed(): boolean { return this.destroyed; }
}

function fakeDeps() {
  const windows: FakeRecorderWindow[] = [];
  return {
    windows,
    deps: {
      createWindow: () => { const win = new FakeRecorderWindow(); windows.push(win); return win; },
      grantDisplayMedia: vi.fn(),
      clearDisplayMedia: vi.fn(),
    },
    clock: { value: 1000 },
  };
}

describe('browser WebM recording settings', () => {
  it('clamps duration to 90 seconds and fps to 1-30', () => {
    expect(normalizeBrowserWebmSettings({ durationMs: 10_000_000, fps: 120, maxWidth: 9999 }))
      .toEqual({ durationMs: BROWSER_WEBM_MAX_DURATION_MS, fps: 30, maxWidth: 3840 });
    expect(normalizeBrowserWebmSettings(null).durationMs).toBe(90_000);
  });

  it('builds a VP8 MediaRecorder script with the duration cap', () => {
    const script = buildBrowserWebmRecorderScript({ durationMs: 12_345, fps: 10, maxWidth: 1280 });
    expect(script).toContain('video/webm;codecs=vp8');
    expect(script).toContain('12345');
    expect(script).toContain('getDisplayMedia');
    expect(script).toContain('__atlasWebmRecording');
  });
});

describe('BrowserWebmRecorder lifecycle', () => {
  it('records through a granted source and completes on stop', async () => {
    const { deps, windows } = fakeDeps();
    const recorder = new BrowserWebmRecorder({ ...deps, nextId: () => 'rec-1', now: () => 42 });
    const started = await recorder.start({ id: 'source' }, { durationMs: 5000 });
    expect(started).toMatchObject({ ok: true, recordingId: 'rec-1', state: 'recording' });
    expect(deps.grantDisplayMedia).toHaveBeenCalledWith({ id: 'source' }, windows[0]);
    const win = windows[0]!;
    win.result = { dataUrl: 'data:video/webm;base64,AAAA', bytes: 4, mimeType: 'video/webm' };
    win.stopResolver?.({ dataUrl: 'data:video/webm;base64,AAAA', bytes: 4, mimeType: 'video/webm' });
    const stopped = await recorder.stop();
    expect(stopped).toMatchObject({ ok: true, recordingId: 'rec-1', bytes: 4 });
    expect(win.destroyed).toBe(true);
    expect(recorder.state().state).toBe('completed');
  });

  it('refuses a second concurrent recording and cleans up on cancel', async () => {
    const { deps, windows } = fakeDeps();
    const recorder = new BrowserWebmRecorder({ ...deps, nextId: () => 'rec-2' });
    await recorder.start({ id: 'source' });
    const second = await recorder.start({ id: 'source' });
    expect(second.ok).toBe(false);
    await recorder.cancel();
    expect(windows[0]!.destroyed).toBe(true);
    expect(recorder.state().state).toBe('canceled');
  });

  it('reports recorder failures without throwing', async () => {
    const { deps, windows } = fakeDeps();
    const recorder = new BrowserWebmRecorder({ ...deps, nextId: () => 'rec-3' });
    await recorder.start({ id: 'source' });
    windows[0]!.stopResolver?.({ dataUrl: 'not-webm', bytes: 0 });
    const stopped = await recorder.stop();
    expect(stopped.ok).toBe(false);
    expect(recorder.state().state).toBe('failed');
  });
});
