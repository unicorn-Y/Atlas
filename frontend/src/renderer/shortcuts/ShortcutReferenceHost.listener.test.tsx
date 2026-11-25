// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defaultBindings, saveBindings } from '../services/shortcuts';
import { ShortcutReferenceHost } from './ShortcutReferenceHost';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const fetchMock = vi.fn(async () => new Response(JSON.stringify({
  bindings: {}, updated_at: -1, revision: null,
}), { status: 200, headers: { 'Content-Type': 'application/json' } }));

let root: Root | null = null;
let container: HTMLDivElement | null = null;
let added: string[] = [];
let removed: string[] = [];
let restoreListeners: (() => void) | null = null;

/**
 * Count window listener registrations. The audit bug was a global keydown
 * effect whose dependency array was missing/churned, so every render removed
 * and re-added the handler.
 */
function instrumentWindowListeners(): void {
  const originalAdd = window.addEventListener.bind(window);
  const originalRemove = window.removeEventListener.bind(window);
  const add = (type: string, listener: EventListenerOrEventListenerObject, options?: boolean | AddEventListenerOptions) => {
    added.push(type);
    originalAdd(type, listener, options);
  };
  const remove = (type: string, listener: EventListenerOrEventListenerObject, options?: boolean | EventListenerOptions) => {
    removed.push(type);
    originalRemove(type, listener, options);
  };
  window.addEventListener = add as unknown as typeof window.addEventListener;
  window.removeEventListener = remove as unknown as typeof window.removeEventListener;
  restoreListeners = () => {
    window.addEventListener = originalAdd as unknown as typeof window.addEventListener;
    window.removeEventListener = originalRemove as unknown as typeof window.removeEventListener;
  };
}

function keydownCount(type: string): number {
  return added.filter((entry) => entry === type).length;
}

function removedCount(type: string): number {
  return removed.filter((entry) => entry === type).length;
}

async function renderHost(apiBaseUrl = 'http://127.0.0.1:8765'): Promise<void> {
  if (root) {
    await act(async () => { root!.render(<ShortcutReferenceHost apiBaseUrl={apiBaseUrl} />); });
    return;
  }
  container = document.createElement('div');
  document.body.appendChild(container);
  await act(async () => {
    root = createRoot(container!);
    root.render(<ShortcutReferenceHost apiBaseUrl={apiBaseUrl} />);
  });
}

async function press(target: EventTarget, init: KeyboardEventInit = {}): Promise<KeyboardEvent> {
  const event = new KeyboardEvent('keydown', {
    key: '/', code: 'Slash', ctrlKey: true, bubbles: true, cancelable: true, ...init,
  });
  await act(async () => { target.dispatchEvent(event); });
  return event;
}

function overlay(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[data-shortcut-reference]');
}

beforeEach(async () => {
  Object.defineProperty(window.navigator, 'platform', { configurable: true, value: 'Win32' });
  Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' });
  localStorage.clear();
  vi.stubGlobal('fetch', fetchMock);
  added = [];
  removed = [];
  instrumentWindowListeners();
  await renderHost();
});

afterEach(async () => {
  if (root) await act(async () => { root!.unmount(); });
  root = null;
  if (container) container.remove();
  container = null;
  document.body.innerHTML = '';
  restoreListeners?.();
  restoreListeners = null;
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('ShortcutReferenceHost global keydown stability', () => {
  it('registers the keydown dispatcher once and never re-binds on re-render', async () => {
    expect(keydownCount('keydown')).toBe(1);
    expect(keydownCount('atlas:open-shortcut-reference')).toBe(1);
    expect(removedCount('keydown')).toBe(0);

    for (let index = 0; index < 6; index += 1) {
      await renderHost(`http://127.0.0.1:8765?v=${index}`);
    }
    expect(keydownCount('keydown')).toBe(1);
    expect(removedCount('keydown')).toBe(0);
    expect(keydownCount('atlas:open-shortcut-reference')).toBe(1);

    // The single stable listener still toggles the reference.
    await press(window);
    expect(overlay()).not.toBeNull();
    await press(window);
    expect(overlay()).toBeNull();

    await act(async () => { root!.unmount(); });
    root = null;
    expect(removedCount('keydown')).toBe(1);
  });

  it('reads the updated binding cache on atlas:shortcuts without re-registering', async () => {
    await press(window);
    const search = document.querySelector<HTMLInputElement>('[aria-label="搜索快捷键"]');
    expect(search).not.toBeNull();

    // Default palette binding is Ctrl+K: the open overlay swallows it.
    const before = await press(search!, { key: 'k', code: 'KeyK', ctrlKey: true });
    expect(before.defaultPrevented).toBe(true);

    await act(async () => {
      saveBindings({ ...defaultBindings(), palette: ['Ctrl+Alt+U'] });
    });
    expect(keydownCount('keydown')).toBe(1);

    const oldCombo = await press(search!, { key: 'k', code: 'KeyK', ctrlKey: true });
    expect(oldCombo.defaultPrevented).toBe(false);

    const newCombo = await press(search!, {
      key: 'u', code: 'KeyU', ctrlKey: true, altKey: true,
    });
    expect(newCombo.defaultPrevented).toBe(true);
    expect(overlay()).not.toBeNull();
  });

  it('still lets a focused recorder own the keyboard', async () => {
    const record = document.createElement('button');
    record.setAttribute('data-shortcut-recorder', '');
    document.body.appendChild(record);
    record.focus();
    const event = await press(record);
    expect(event.defaultPrevented).toBe(false);
    expect(overlay()).toBeNull();
    record.remove();
  });
});