import { describe, expect, it, vi } from 'vitest';
import {
  applyTitlebarAppearance, bindTitlebarAppearance, isTitlebarColor, isTitlebarRole, resolveTitlebarAppearance, TITLEBAR_HEIGHT, TITLEBAR_PALETTES,
} from './titlebar.js';
import type { TitlebarTarget } from './titlebar.js';

interface FakeTarget {
  setTitleBarOverlay: ReturnType<typeof vi.fn>;
  on: (event: string, listener: () => void) => void;
  handlers: Record<string, () => void>;
  destroyed: boolean;
  isDestroyed: () => boolean;
  maximize: ReturnType<typeof vi.fn>;
  unmaximize: ReturnType<typeof vi.fn>;
  minimize: ReturnType<typeof vi.fn>;
  restore: ReturnType<typeof vi.fn>;
}

const asTarget = (target: FakeTarget) => target as unknown as TitlebarTarget;

function target(): FakeTarget {
  const handlers: Record<string, () => void> = {};
  const fake: FakeTarget = {
    setTitleBarOverlay: vi.fn(),
    on: (event, listener) => { handlers[event] = listener; },
    handlers,
    destroyed: false,
    isDestroyed: () => fake.destroyed,
    maximize: vi.fn(),
    unmaximize: vi.fn(),
    minimize: vi.fn(),
    restore: vi.fn(),
  };
  return fake;
}

describe('titlebar appearance', () => {
  it('resolves the main and secondary role palettes and accepts explicit CSS colors', () => {
    expect(resolveTitlebarAppearance('main')).toEqual(TITLEBAR_PALETTES.main);
    expect(resolveTitlebarAppearance('conversation')).toEqual(TITLEBAR_PALETTES.conversation);
    expect(resolveTitlebarAppearance('side-chat', { color: 'rgba(0, 0, 0, 0.5)', symbolColor: '#ABC' }))
      .toEqual({ color: 'rgba(0, 0, 0, 0.5)', symbolColor: '#ABC' });
  });

  it('rejects unknown roles and malformed colors', () => {
    expect(() => resolveTitlebarAppearance('dock')).toThrow('未知的窗口角色。');
    for (const color of ['red', '#1', '#123456789', 'rgb()', 42, '']) {
      expect(isTitlebarColor(color)).toBe(false);
      expect(() => resolveTitlebarAppearance('main', { color: color as string })).toThrow('标题栏颜色无效。');
    }
    expect(isTitlebarRole('main')).toBe(true);
    expect(isTitlebarRole('webview')).toBe(false);
  });

  it('applies a role overlay without maximizing, restoring or minimizing the window', () => {
    const win = target();
    const state = applyTitlebarAppearance(asTarget(win), 'main', { color: '#112233', symbolColor: '#FFFFFF' });
    expect(state).toEqual({ role: 'main', color: '#112233', symbolColor: '#FFFFFF', height: TITLEBAR_HEIGHT, applied: true });
    expect(win.setTitleBarOverlay).toHaveBeenCalledWith({ color: '#112233', symbolColor: '#FFFFFF', height: TITLEBAR_HEIGHT });
    expect(win.maximize).not.toHaveBeenCalled();
    expect(win.unmaximize).not.toHaveBeenCalled();
    expect(win.minimize).not.toHaveBeenCalled();
    expect(win.restore).not.toHaveBeenCalled();
  });

  it('reports applied:false for a platform without the overlay API', () => {
    const bare: TitlebarTarget = { isDestroyed: () => false };
    expect(applyTitlebarAppearance(bare, 'conversation')).toMatchObject({ role: 'conversation', applied: false, height: TITLEBAR_HEIGHT });
  });

  it('reports applied:false when the window was created without titleBarOverlay', () => {
    // Electron has setTitleBarOverlay on every window but throws
    // "Titlebar overlay is not enabled"; Atlas main window uses titleBarStyle
    // 'hidden' and draws its own title bar.
    const win = target();
    win.setTitleBarOverlay.mockImplementation(() => { throw new TypeError('Titlebar overlay is not enabled'); });
    const state = applyTitlebarAppearance(asTarget(win), 'main', { color: '#112233' });
    expect(state).toMatchObject({ role: 'main', color: '#112233', applied: false, height: TITLEBAR_HEIGHT });
    expect(win.maximize).not.toHaveBeenCalled();
    expect(win.restore).not.toHaveBeenCalled();
  });

  it('re-applies the last palette after restore/unmaximize/maximize', () => {
    const win = target();
    bindTitlebarAppearance(asTarget(win), 'main');
    applyTitlebarAppearance(asTarget(win), 'main', { color: '#010203', symbolColor: '#F0F0F0' });
    expect(win.setTitleBarOverlay).toHaveBeenCalledOnce();
    for (const event of ['restore', 'unmaximize', 'maximize']) win.handlers[event]();
    expect(win.setTitleBarOverlay).toHaveBeenCalledTimes(4);
    expect(win.setTitleBarOverlay.mock.calls.at(-1)?.[0]).toEqual({ color: '#010203', symbolColor: '#F0F0F0', height: TITLEBAR_HEIGHT });
  });

  it('does not re-apply after the window is destroyed or before colors were applied', () => {
    const win = target();
    bindTitlebarAppearance(asTarget(win), 'main');
    win.handlers.unmaximize();
    expect(win.setTitleBarOverlay).not.toHaveBeenCalled();
    applyTitlebarAppearance(asTarget(win), 'main');
    win.destroyed = true;
    win.handlers.maximize();
    expect(win.setTitleBarOverlay).toHaveBeenCalledOnce();
  });
});