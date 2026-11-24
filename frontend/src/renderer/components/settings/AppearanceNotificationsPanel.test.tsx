// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import AppearanceNotificationsPanel from './AppearanceNotificationsPanel';
import { cleanup, mount } from '../primitives/testUtils';
import { loadLocaleNamespace, saveLocale } from '../../services/i18n';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
  saveLocale('zh-CN');
});

function setInputValue(input: HTMLInputElement, value: string): void {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

describe('AppearanceNotificationsPanel locale resources', () => {
  it('loads English settings copy and preserves notification preference behavior across reopen', async () => {
    saveLocale('en-US');
    await act(async () => { await loadLocaleNamespace('settings', 'en-US'); });

    const props = { theme: 'dark' as const, onThemeChange: () => {}, username: 'Ada', onSaveUsername: () => {}, section: 'all' as const };
    const first = document.createElement('div');
    document.body.append(first);
    const { createRoot } = await import('react-dom/client');
    const root = createRoot(first);
    await act(async () => { root.render(<AppearanceNotificationsPanel {...props} />); });
    expect(first.textContent).toContain('Interface language');
    expect(first.textContent).toContain('Notification level');
    expect(first.querySelector('[aria-label="Enable desktop notifications"]')).not.toBeNull();
    await act(async () => { root.unmount(); });
    first.remove();

    const second = document.createElement('div');
    document.body.append(second);
    const reopened = createRoot(second);
    await act(async () => { reopened.render(<AppearanceNotificationsPanel {...props} />); });
    expect(second.textContent).toContain('Enable desktop notifications');
    await act(async () => { reopened.unmount(); });
    second.remove();
  });

  it('localizes the selector label and keeps preference updates persisted', async () => {
    const { mount } = await import('../primitives/testUtils');
    saveLocale('zh-CN');
    const { container } = mount(<AppearanceNotificationsPanel theme="dark" onThemeChange={() => {}} username="Ada" onSaveUsername={() => {}} section="all" />);
    expect(container.querySelector('[aria-label="界面语言"]')).not.toBeNull();
    const toggle = container.querySelector('[role="switch"][aria-label="启用桌面通知"]') as HTMLElement;
    expect(toggle).not.toBeNull();
    act(() => toggle.click());
    expect(JSON.parse(localStorage.getItem('atlas.preference.notifications')!).enabled).toBe(false);
  });

  it('marks a modified custom-theme draft as dirty until it is saved', () => {
    saveLocale('zh-CN');
    const { container } = mount(<AppearanceNotificationsPanel theme="dark" onThemeChange={() => {}} username="Ada" onSaveUsername={() => {}} section="appearance" />);
    expect(container.querySelector('[data-theme-dirty]')).toBeNull();
    const name = container.querySelector('[aria-label="主题名称"]') as HTMLInputElement;
    expect(name).not.toBeNull();
    act(() => setInputValue(name, '我的新主题'));
    const dirty = container.querySelector('[data-theme-dirty]');
    expect(dirty).not.toBeNull();
    expect(dirty?.textContent).toContain('未保存的修改');
  });

  it('rolls an optimistic notification toggle back when the preference cannot persist', () => {
    saveLocale('zh-CN');
    const stored = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => stored.get(key) ?? null,
      setItem: () => { throw new Error('quota exceeded'); },
      removeItem: (key: string) => { stored.delete(key); },
    });
    const onToast = vi.fn();
    const { container } = mount(<AppearanceNotificationsPanel theme="dark" onThemeChange={() => {}} username="Ada" onSaveUsername={() => {}} section="notifications" onToast={onToast} />);
    const toggle = container.querySelector('[role="switch"][aria-label="启用桌面通知"]') as HTMLElement;
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    act(() => toggle.click());
    // The write failed silently in the service; the panel detects the mismatch
    // and restores the previous value instead of lying about persistence.
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(onToast).toHaveBeenCalledWith(expect.stringContaining('已恢复原来的值'));
  });
});
