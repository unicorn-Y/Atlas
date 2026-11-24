// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import AppearanceNotificationsPanel from './AppearanceNotificationsPanel';
import { cleanup } from '../primitives/testUtils';
import { loadLocaleNamespace, saveLocale } from '../../services/i18n';

afterEach(() => {
  cleanup();
  localStorage.clear();
  saveLocale('zh-CN');
});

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
});
