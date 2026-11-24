// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ShortcutReferenceHost,
  inspectReferenceModals,
  isAppGlobalKey,
  isShortcutRecorderTarget,
} from './ShortcutReferenceHost';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const fetchMock = vi.fn(async () => new Response(JSON.stringify({
  bindings: {}, updated_at: -1, revision: null,
}), { status: 200, headers: { 'Content-Type': 'application/json' } }));

let root: Root | null = null;
let container: HTMLDivElement | null = null;

async function renderHost(): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  await act(async () => {
    root = createRoot(container!);
    root.render(<ShortcutReferenceHost apiBaseUrl="http://127.0.0.1:8765" />);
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

function settingsDialog(): HTMLElement {
  const dialog = document.createElement('div');
  dialog.setAttribute('role', 'dialog');
  const close = document.createElement('button');
  close.setAttribute('aria-label', '关闭设置');
  dialog.appendChild(close);
  document.body.appendChild(dialog);
  return dialog;
}

function otherDialog(label = '另一个模态'): HTMLElement {
  const dialog = document.createElement('div');
  dialog.setAttribute('role', 'dialog');
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-label', label);
  document.body.appendChild(dialog);
  return dialog;
}

beforeEach(async () => {
  Object.defineProperty(window.navigator, 'platform', { configurable: true, value: 'Win32' });
  Object.defineProperty(window.navigator, 'userAgent', { configurable: true, value: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' });
  localStorage.clear();
  vi.stubGlobal('fetch', fetchMock);
  await renderHost();
});

afterEach(async () => {
  if (root) await act(async () => { root!.unmount(); });
  root = null;
  if (container) container.remove();
  container = null;
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('shortcut reference modal resolution', () => {
  it('classifies settings as the only stackable modal and every other dialog as blocked', () => {
    const settings = settingsDialog();
    expect(inspectReferenceModals(document)).toEqual({ settings, other: null });
    const other = otherDialog();
    expect(inspectReferenceModals(document)).toEqual({ settings, other });
    settings.remove();
    expect(inspectReferenceModals(document)).toEqual({ settings: null, other });
    other.remove();
    expect(inspectReferenceModals(document)).toEqual({ settings: null, other: null });
  });

  it('recognises recorder targets and the App-level extra global keys', () => {
    const record = document.createElement('button');
    record.setAttribute('data-shortcut-recorder', '');
    document.body.appendChild(record);
    expect(isShortcutRecorderTarget(record)).toBe(true);
    expect(isShortcutRecorderTarget(document.body)).toBe(false);
    expect(isAppGlobalKey({ key: '?', code: 'Slash', ctrlKey: false, metaKey: false, altKey: false, shiftKey: false })).toBe(true);
    expect(isAppGlobalKey({ key: 'k', code: 'KeyK', ctrlKey: true, metaKey: false, altKey: false, shiftKey: false })).toBe(false);
  });
});

describe('ShortcutReferenceHost', () => {
  it('opens and closes with Ctrl+/ through the real window keydown path', async () => {
    expect(overlay()).toBeNull();
    await press(window);
    expect(overlay()).not.toBeNull();
    expect(overlay()?.getAttribute('data-shortcut-reference-variant')).toBe('standalone');
    await press(window);
    expect(overlay()).toBeNull();
  });

  it('opens from the settings visible entry and stacks inside the Settings dialog', async () => {
    const settings = settingsDialog();
    await act(async () => { window.dispatchEvent(new Event('atlas:open-shortcut-reference')); });
    const reference = overlay();
    expect(reference).not.toBeNull();
    expect(settings.contains(reference!)).toBe(true);
    expect(reference!.getAttribute('data-shortcut-reference-variant')).toBe('embedded');
    expect(document.querySelectorAll('[data-shortcut-reference]')).toHaveLength(1);
    await press(window);
    expect(overlay()).toBeNull();
    settings.remove();
  });

  it('blocks with reason modal when another dialog is open, then opens after it closes', async () => {
    const other = otherDialog();
    await press(window);
    expect(overlay()).toBeNull();
    const blocked = document.querySelector('[data-reference-blocked="modal"]');
    expect(blocked).not.toBeNull();
    expect(blocked?.textContent).toContain('modal');
    other.remove();
    await press(window);
    expect(overlay()).not.toBeNull();
  });

  it('suppresses the toggle while a shortcut recorder owns the keyboard', async () => {
    const record = document.createElement('button');
    record.setAttribute('data-shortcut-recorder', '');
    document.body.appendChild(record);
    record.focus();
    await press(record);
    expect(overlay()).toBeNull();
    expect(document.querySelector('[data-reference-blocked]')).toBeNull();
    record.remove();
  });

  it('swallows App-level shortcuts while open and closes on Escape', async () => {
    await press(window);
    const search = document.querySelector<HTMLInputElement>('[aria-label="搜索快捷键"]');
    expect(search).not.toBeNull();

    const palette = await press(search!, { key: 'k', code: 'KeyK', ctrlKey: true });
    expect(palette.defaultPrevented).toBe(true);
    expect(overlay()).not.toBeNull();

    const question = await press(search!, { key: '?', code: 'Slash', ctrlKey: false, shiftKey: true });
    expect(question.defaultPrevented).toBe(true);
    expect(overlay()).not.toBeNull();

    await press(search!, { key: 'Escape', code: 'Escape', ctrlKey: false });
    expect(overlay()).toBeNull();
  });
});