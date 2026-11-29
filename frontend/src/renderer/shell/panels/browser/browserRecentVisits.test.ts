import { describe, expect, it } from 'vitest';
import {
  BrowserRecentVisitsStore,
  MAX_BROWSER_RECENT_VISITS,
  MAX_BROWSER_VISIT_SCOPES,
  normalizeBrowserVisitUrl,
  type BrowserVisitStorage,
} from './browserRecentVisits.js';

function memory(): BrowserVisitStorage {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
    removeItem: (key) => { values.delete(key); },
  };
}

describe('browser recent visits', () => {
  it('normalizes only credential-free http(s) URLs and drops hashes', () => {
    expect(normalizeBrowserVisitUrl('https://example.com/a#part')?.url).toBe('https://example.com/a');
    expect(normalizeBrowserVisitUrl('file:///etc/passwd')).toBeNull();
    expect(normalizeBrowserVisitUrl('https://user:pass@example.com')).toBeNull();
    expect(normalizeBrowserVisitUrl('javascript:alert(1)')).toBeNull();
  });

  it('records newest first, dedupes by URL and caps at 20', () => {
    let clock = 1;
    const store = new BrowserRecentVisitsStore(memory(), () => clock++);
    for (let index = 0; index < 25; index += 1) {
      store.record('project', `https://example.com/page-${index}`, `Page ${index}`);
    }
    const visits = store.list('project');
    expect(visits.length).toBe(MAX_BROWSER_RECENT_VISITS);
    expect(visits[0]!.url).toBe('https://example.com/page-24');
    store.record('project', 'https://example.com/page-10', 'Updated');
    const refreshed = store.list('project');
    expect(refreshed.length).toBe(MAX_BROWSER_RECENT_VISITS);
    expect(refreshed[0]!.url).toBe('https://example.com/page-10');
    expect(refreshed[0]!.title).toBe('Updated');
  });

  it('keeps scopes isolated and prunes to 50 scopes', () => {
    const store = new BrowserRecentVisitsStore(memory());
    store.record('a', 'https://a.example/', 'A');
    store.record('b', 'https://b.example/', 'B');
    expect(store.list('a').map((item) => item.url)).toEqual(['https://a.example/']);
    for (let index = 0; index < MAX_BROWSER_VISIT_SCOPES + 10; index += 1) {
      store.record(`scope-${index}`, `https://s${index}.example/`, 'S');
    }
    const serialized = JSON.parse((store as unknown as { storage: BrowserVisitStorage }).storage.getItem('atlas.browser.recentVisits.v1')!);
    expect(Object.keys(serialized.scopes).length).toBe(MAX_BROWSER_VISIT_SCOPES);
  });

  it('removes one visit and clears a scope or everything', () => {
    const store = new BrowserRecentVisitsStore(memory());
    store.record('a', 'https://a.example/', 'A');
    store.record('a', 'https://b.example/', 'B');
    expect(store.remove('a', 'https://a.example/')).toBe(true);
    expect(store.remove('a', 'https://a.example/')).toBe(false);
    expect(store.list('a').length).toBe(1);
    store.clear('a');
    expect(store.list('a')).toEqual([]);
    store.record('b', 'https://b.example/', 'B');
    store.clear();
    expect(store.list('b')).toEqual([]);
  });

  it('ignores corrupt storage safely', () => {
    const storage = memory();
    storage.setItem('atlas.browser.recentVisits.v1', '{broken');
    const store = new BrowserRecentVisitsStore(storage);
    expect(store.list('project')).toEqual([]);
    expect(store.record('project', 'https://example.com', 'Example')).not.toBeNull();
  });
});
