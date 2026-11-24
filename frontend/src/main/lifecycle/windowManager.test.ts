import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it, vi } from 'vitest';
import {
  ATLAS_WINDOW_BACKGROUND,
  CONVERSATION_WINDOW_SPEC,
  MAIN_WINDOW_MIN_SIZE,
  SIDE_CHAT_WINDOW_SPEC,
  VOICE_HUD_WINDOW_SPEC,
  WindowRegistry,
  auxiliaryPageTarget,
  auxiliaryWindowKey,
  baseWebPreferences,
  conversationWindowKey,
  createAuxiliaryWindow,
  mainWindowOptions,
  preloadPathFor,
  sideChatWindowKey,
  windowOptionsForSpec,
  type AuxiliaryWindowLike,
  type ManagedWindow,
} from './windowManager.js';

const APP_ROOT = path.resolve('/atlas-app');
const MAIN_DIR = path.join(APP_ROOT, 'dist-electron', 'main');

class FakeWindow implements AuxiliaryWindowLike {
  destroyed = false;
  loaded: string[] = [];
  closed: (() => void) | null = null;

  on(event: 'closed', listener: () => void): unknown {
    if (event === 'closed') this.closed = listener;
    return this;
  }

  isDestroyed(): boolean {
    return this.destroyed;
  }

  loadURL(url: string): unknown {
    this.loaded.push(url);
    return Promise.resolve();
  }

  /** 模拟用户关窗：先置销毁再触发 closed（与 Electron 的事件顺序一致）。 */
  close(): void {
    this.destroyed = true;
    this.closed?.();
  }
}

// 编译期契约：真实 BrowserWindow 可直接作为注册表元素（无需包装）。
const acceptsBrowserWindowRegistry = (registry: WindowRegistry<Electron.BrowserWindow>): number =>
  registry.conversationIds().size;
void acceptsBrowserWindowRegistry;

describe('webPreferences baseline', () => {
  it('always enforces isolation, no node integration and the sandbox', () => {
    const preferences = baseWebPreferences();
    expect(preferences).toMatchObject({ contextIsolation: true, nodeIntegration: false, sandbox: true });
    expect(preferences.webviewTag).toBeUndefined();
    expect(preferences.backgroundThrottling).toBeUndefined();
  });

  it('adds opt-ins without letting them override the baseline', () => {
    const preferences = baseWebPreferences({ preload: 'C:\\preload\\index.cjs', webviewTag: true, backgroundThrottling: false });
    expect(preferences).toEqual({
      preload: 'C:\\preload\\index.cjs', contextIsolation: true, nodeIntegration: false, sandbox: true,
      webviewTag: true, backgroundThrottling: false,
    });
  });

  it('derives the preload path from the compiled main directory', () => {
    expect(preloadPathFor(MAIN_DIR)).toBe(path.join(APP_ROOT, 'dist-electron', 'preload', 'index.cjs'));
  });
});

describe('window specs and options', () => {
  it('builds options from the side-chat spec with the shared background and baseline', () => {
    const options = windowOptionsForSpec({ spec: SIDE_CHAT_WINDOW_SPEC, mainDir: MAIN_DIR });
    expect(options).toMatchObject({
      width: 720, height: 680, minWidth: 480, minHeight: 420,
      title: 'Atlas · 旁聊', show: false, backgroundColor: ATLAS_WINDOW_BACKGROUND,
    });
    expect(options.webPreferences).toMatchObject({
      contextIsolation: true, nodeIntegration: false, sandbox: true, webviewTag: true, backgroundThrottling: true,
    });
    // spec 专属字段不能漏进构造参数。
    expect(options).not.toHaveProperty('followGuiVisibility');
    expect(options).not.toHaveProperty('webviewTag');
  });

  it('follows the GUI_HIDDEN automation switch for full app windows', () => {
    const hidden = windowOptionsForSpec({ spec: CONVERSATION_WINDOW_SPEC, mainDir: MAIN_DIR, guiHidden: true });
    expect(hidden.webPreferences?.backgroundThrottling).toBe(false);
    const shown = windowOptionsForSpec({ spec: CONVERSATION_WINDOW_SPEC, mainDir: MAIN_DIR, guiHidden: false });
    expect(shown.webPreferences?.backgroundThrottling).toBe(true);
  });

  it('keeps the voice HUD unthrottled in the background', () => {
    const options = windowOptionsForSpec({ spec: VOICE_HUD_WINDOW_SPEC, mainDir: MAIN_DIR, guiHidden: true });
    expect(options.webPreferences?.backgroundThrottling).toBe(false);
    expect(options).toMatchObject({ frame: false, transparent: true, skipTaskbar: true, alwaysOnTop: true });
  });

  it('builds the main window with dynamic bounds but fixed chrome and baseline security', () => {
    const options = mainWindowOptions({
      bounds: { x: 10, y: 20, width: 1440, height: 920 },
      mainDir: MAIN_DIR,
      guiHidden: false,
      icon: 'icon.png',
    });
    expect(options).toMatchObject({
      x: 10, y: 20, width: 1440, height: 920, ...MAIN_WINDOW_MIN_SIZE,
      titleBarStyle: 'hidden', show: false, icon: 'icon.png', backgroundColor: ATLAS_WINDOW_BACKGROUND,
    });
    expect(options.webPreferences).toMatchObject({ sandbox: true, webviewTag: true });
  });
});

describe('auxiliary page targets', () => {
  it('loads packaged pages from the same renderer entry directory', () => {
    const target = auxiliaryPageTarget({
      mainDir: MAIN_DIR,
      page: 'task-hud.html',
      query: 'mode=compact',
      exists: () => true,
    });
    expect(target).toMatchObject({ kind: 'file', entryResolved: true });
    expect(target.pagePath).toBe(path.join(APP_ROOT, 'dist', 'task-hud.html'));
    expect(fileURLToPath(target.url)).toBe(path.join(APP_ROOT, 'dist', 'task-hud.html'));
    expect(new URL(target.url).searchParams.get('mode')).toBe('compact');
  });

  it('diverts to the dev server when present', () => {
    const target = auxiliaryPageTarget({
      mainDir: MAIN_DIR, page: 'pet-overlay.html', devServerUrl: 'http://127.0.0.1:5173/', hash: '/idle',
    });
    expect(target).toEqual({ kind: 'dev', url: 'http://127.0.0.1:5173/pet-overlay.html#/idle', entryResolved: true });
  });

  it('reports a missing packaged renderer instead of silently loading a fantasy path', () => {
    const target = auxiliaryPageTarget({ mainDir: MAIN_DIR, page: 'voice-hud.html', exists: () => false });
    expect(target.entryResolved).toBe(false);
    expect(target.pagePath).toBe(path.join(APP_ROOT, 'dist', 'voice-hud.html'));
  });

  it('creates, registers and loads an auxiliary window in one step', () => {
    const created: FakeWindow[] = [];
    const result = createAuxiliaryWindow(
      { spec: SIDE_CHAT_WINDOW_SPEC, mainDir: MAIN_DIR, page: 'task-hud.html', exists: () => true },
      () => {
        const window = new FakeWindow();
        created.push(window);
        return window;
      },
    );
    expect(created).toHaveLength(1);
    expect(result.window.loaded).toEqual([result.target.url]);
    expect(result.options.webPreferences).toMatchObject({ sandbox: true, preload: preloadPathFor(MAIN_DIR) });
  });
});

describe('window ownership registry', () => {
  it('drops ownership when the window closes', () => {
    const registry = new WindowRegistry<FakeWindow>();
    const window = new FakeWindow();
    registry.set(conversationWindowKey('conv-1'), window);
    expect(registry.has(conversationWindowKey('conv-1'))).toBe(true);
    expect(registry.conversationIds()).toEqual(new Set(['conv-1']));
    window.close();
    expect(registry.has(conversationWindowKey('conv-1'))).toBe(false);
  });

  it('does not let a replaced window remove the new registration', () => {
    const registry = new WindowRegistry<FakeWindow>();
    const first = new FakeWindow();
    const second = new FakeWindow();
    registry.set(sideChatWindowKey('conv-2'), first);
    registry.set(sideChatWindowKey('conv-2'), second);
    first.close();
    expect(registry.get(sideChatWindowKey('conv-2'))).toBe(second);
    second.close();
    expect(registry.get(sideChatWindowKey('conv-2'))).toBeUndefined();
  });

  it('lazily forgets destroyed windows even without a closed event', () => {
    const registry = new WindowRegistry<FakeWindow>();
    const window = new FakeWindow();
    registry.set(auxiliaryWindowKey('task-hud.html'), window);
    window.destroyed = true;
    expect(registry.has(auxiliaryWindowKey('task-hud.html'))).toBe(false);
    expect(registry.values()).toEqual([]);
  });

  it('only deletes the registration it owns', () => {
    const registry = new WindowRegistry<FakeWindow>();
    const registered = new FakeWindow();
    const stranger = new FakeWindow();
    registry.set('main', registered);
    expect(registry.delete('main', stranger)).toBe(false);
    expect(registry.has('main')).toBe(true);
    expect(registry.delete('main', registered)).toBe(true);
  });

  it('exposes the conversation ownership table second-instance routing consumes', () => {
    const registry = new WindowRegistry<FakeWindow>();
    registry.set(conversationWindowKey('a'), new FakeWindow());
    registry.set(conversationWindowKey('b'), new FakeWindow());
    registry.set(sideChatWindowKey('a'), new FakeWindow());
    registry.set('main', new FakeWindow());
    expect([...registry.conversationIds()].sort()).toEqual(['a', 'b']);
    expect(registry.keys().sort()).toEqual(['conversation:a', 'conversation:b', 'main', 'side-chat:a']);
  });
});

describe('registry generics', () => {
  it('accepts the minimal window surface', () => {
    const registry = new WindowRegistry<ManagedWindow>();
    const window: ManagedWindow = { on: vi.fn(), isDestroyed: () => false };
    registry.set('main', window);
    expect(registry.get('main')).toBe(window);
  });
});