import { describe, expect, it } from 'vitest';
import {
  CUA_PIP_HEIGHT,
  CUA_PIP_WIDTH,
  CuaPipSessionTracker,
  computeCuaPipBounds,
  normalizeCuaPipContent,
  normalizeCuaPipTargetWindow,
  normalizeCuaPipThumbnail,
  pickCuaPipCaptureSource,
} from './cuaOverlayPip.js';

describe('CUA PiP bounds', () => {
  it('pins to the bottom-right of a work area', () => {
    expect(computeCuaPipBounds({ x: 0, y: 0, width: 1920, height: 1080 })).toEqual({
      x: 1920 - CUA_PIP_WIDTH - 12,
      y: 1080 - CUA_PIP_HEIGHT - 12,
      width: CUA_PIP_WIDTH,
      height: CUA_PIP_HEIGHT,
    });
  });

  it('handles negative-origin displays and tiny work areas', () => {
    expect(computeCuaPipBounds({ x: -1920, y: -200, width: 1920, height: 1080 }).x).toBe(-CUA_PIP_WIDTH - 12);
    const tiny = computeCuaPipBounds({ x: 0, y: 0, width: 200, height: 120 });
    expect(tiny.width).toBe(200);
    expect(tiny.x).toBe(0);
  });
});

describe('CUA PiP content', () => {
  it('normalizes statuses and bounds text', () => {
    const content = normalizeCuaPipContent({
      sessionId: 's-1', title: '  Agent\nclicking  ', detail: 'x'.repeat(500), status: 'confirm',
    });
    expect(content.status).toBe('waiting');
    expect(content.title).toBe('Agent clicking');
    expect(content.detail.length).toBe(300);
  });

  it('only accepts bounded image data URLs', () => {
    expect(normalizeCuaPipThumbnail('data:image/png;base64,AAAA')).toBe('data:image/png;base64,AAAA');
    expect(normalizeCuaPipThumbnail('javascript:alert(1)')).toBe('');
    expect(normalizeCuaPipThumbnail('data:text/html;base64,AAAA')).toBe('');
    expect(normalizeCuaPipThumbnail('data:image/png;base64,' + 'A'.repeat(1_500_001))).toBe('');
  });

  it('normalizes and preserves the target window title', () => {
    expect(normalizeCuaPipTargetWindow('  Notepad\n- untitled  ')).toBe('Notepad - untitled');
    expect(normalizeCuaPipContent({ target_window: '  Visual Studio Code  ' }).targetWindow).toBe('Visual Studio Code');
    const tracker = new CuaPipSessionTracker(() => 1000);
    tracker.begin('session-a', '电脑操控');
    tracker.update({ sessionId: 'session-a', targetWindow: 'Notepad', status: 'running' });
    tracker.update({ sessionId: 'session-a', status: 'running' });
    expect(tracker.current().targetWindow).toBe('Notepad');
  });

  it('crops the live PiP to the driven window and falls back to the primary display', () => {
    const sources = [
      { id: 'window:1:0', name: 'Atlas', display_id: '1' },
      { id: 'window:2:0', name: 'Visual Studio Code - main.ts', display_id: '1' },
      { id: 'window:3:0', name: 'Notepad', display_id: '1' },
      { id: 'screen:1:0', name: 'Screen 1', display_id: '1' },
    ];
    expect(normalizeCuaPipTargetWindow(' Visual Studio Code - main.ts ')).toBe('Visual Studio Code - main.ts');
    expect(pickCuaPipCaptureSource(sources, { targetWindow: 'Visual Studio Code - main.ts' })?.name).toBe('Visual Studio Code - main.ts');
    expect(pickCuaPipCaptureSource(sources, { targetWindow: 'Visual Studio Code' })?.name).toBe('Visual Studio Code - main.ts');
    expect(pickCuaPipCaptureSource(sources, { targetWindow: 'missing', displayId: '1' })?.id).toBe('screen:1:0');
    expect(pickCuaPipCaptureSource([], { targetWindow: 'Notepad' })).toBeUndefined();
  });

  it('ignores updates from a different session and hides on end', () => {
    const tracker = new CuaPipSessionTracker(() => 1000);
    const begun = tracker.begin('session-a', '电脑操控');
    expect(begun.visible).toBe(true);
    expect(begun.status).toBe('running');
    tracker.update({ sessionId: 'session-b', title: 'other', status: 'done' });
    expect(tracker.current().sessionId).toBe('session-a');
    expect(tracker.current().title).toBe('电脑操控');
    const updated = tracker.update({ sessionId: 'session-a', status: 'done', thumbnail: 'data:image/png;base64,AAAA' });
    expect(updated.status).toBe('done');
    expect(updated.thumbnail).toContain('base64');
    const ended = tracker.end('session-b');
    expect(ended.visible).toBe(true);
    expect(tracker.end('session-a').visible).toBe(false);
  });
});
