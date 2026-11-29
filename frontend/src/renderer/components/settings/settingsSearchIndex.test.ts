import { describe, expect, it } from 'vitest';
import {
  SETTINGS_SEARCH_ITEMS, searchSettings, settingsItemsForPlatform,
} from './settingsSearchIndex';

describe('settings search index', () => {
  it('finds a concrete setting by its title before a keyword-only match', () => {
    const results = searchSettings('字体');
    expect(results[0]?.id).toBe('appearance.font');
    expect(results.some((item) => item.pane === 'appearance')).toBe(true);
  });

  it('matches english keywords such as api key and theme', () => {
    expect(searchSettings('api key').map((item) => item.id)).toContain('models.api-key');
    expect(searchSettings('dark').map((item) => item.pane)).toContain('appearance');
  });

  it('returns nothing for an empty query and hides non-matching entries', () => {
    expect(searchSettings('   ')).toEqual([]);
    expect(searchSettings('不存在的设置项xyz')).toEqual([]);
  });

  it('filters desktop-only entries on the web platform', () => {
    const desktop = settingsItemsForPlatform(SETTINGS_SEARCH_ITEMS, 'desktop').map((item) => item.id);
    const web = settingsItemsForPlatform(SETTINGS_SEARCH_ITEMS, 'web').map((item) => item.id);
    expect(desktop).toContain('resources.manager');
    expect(web).not.toContain('resources.manager');
    expect(web).not.toContain('secrets.keyring');
    expect(web).toContain('appearance.theme');
  });

  it('respects the requested result limit', () => {
    const results = searchSettings('模型', { limit: 3 });
    expect(results.length).toBeLessThanOrEqual(3);
  });
});
