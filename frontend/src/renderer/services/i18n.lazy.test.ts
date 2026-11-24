import { describe, expect, it, vi } from 'vitest';

/** R2-1: the 588 KB en-US catalog must stay out of the Chinese-default module graph.
 * These assertions load the module dynamically so `vi.resetModules()` gives a fresh
 * instance whose lazy flag is still false. */
describe('lazy en-US locale catalog', () => {
  it('returns Chinese source until the English catalog is loaded on demand', async () => {
    vi.resetModules();
    const i18n = await import('./i18n');
    expect(i18n.isLocaleMessagesLoaded('en-US')).toBe(false);
    expect(i18n.isLocaleMessagesLoaded('zh-CN')).toBe(true);
    expect(i18n.t('通知级别', 'en-US')).toBe('通知级别');
    expect(i18n.t('通知级别', 'zh-CN')).toBe('通知级别');

    const loading = i18n.loadLocaleMessages('en-US');
    // Concurrent callers share one dynamic import.
    expect(i18n.loadLocaleMessages('en-US')).toBe(loading);
    await loading;
    expect(i18n.isLocaleMessagesLoaded('en-US')).toBe(true);
    expect(i18n.t('通知级别', 'en-US')).toBe('Notification level');
    expect(i18n.t('Atlas 3.0 已更新。', 'en-US')).toBe('Atlas 3.0 has been updated.');
  });

  it('keeps bare single-character labels out of whole-page translation', async () => {
    vi.resetModules();
    const i18n = await import('./i18n');
    await i18n.loadLocaleMessages('en-US');
    // 目录里已删除“与/开/关/中/高/低”这类高误伤短键。
    expect(i18n.t('与', 'en-US')).toBe('与');
    expect(i18n.t('开', 'en-US')).toBe('开');
    expect(i18n.t('高', 'en-US')).toBe('高');
  });
});