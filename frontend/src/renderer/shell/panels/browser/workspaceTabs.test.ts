// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from 'vitest';
import {
  MAX_PERSISTED_BROWSER_TABS,
  browserWorkspaceKey,
  clearWorkspaceTabs,
  loadWorkspaceTabs,
  saveWorkspaceTabs,
} from './workspaceTabs';

const WORKSPACE_A = 'C:\\Projects\\Alpha';
const WORKSPACE_B = 'C:\\Projects\\Beta';

function tab(id: number, url: string, title = url) {
  return {
    id,
    initialUrl: url,
    url,
    address: url,
    title,
    zoom: 1,
    lastActivatedAt: 100 - id,
  };
}

beforeEach(() => localStorage.clear());

describe('browserWorkspaceKey', () => {
  it('normalizes Windows separators and case but keeps POSIX paths distinct', () => {
    expect(browserWorkspaceKey('C:\\Projects\\Alpha\\')).toBe('c:/projects/alpha');
    expect(browserWorkspaceKey('C:/Projects/Alpha')).toBe('c:/projects/alpha');
    expect(browserWorkspaceKey('/home/user/Alpha/')).toBe('/home/user/Alpha');
    expect(browserWorkspaceKey('')).toBeNull();
    expect(browserWorkspaceKey(null)).toBeNull();
  });
});

describe('workspace tab snapshots', () => {
  it('saves and restores tabs independently per workspace', () => {
    saveWorkspaceTabs(WORKSPACE_A, [tab(0, 'https://a.example.test/one'), tab(1, 'https://a.example.test/two')], 1);
    saveWorkspaceTabs(WORKSPACE_B, [tab(0, 'https://b.example.test/')], 0);

    expect(loadWorkspaceTabs(WORKSPACE_A)).toMatchObject({
      version: 1,
      activeIndex: 1,
      tabs: [
        { initialUrl: 'https://a.example.test/one', url: 'https://a.example.test/one' },
        { initialUrl: 'https://a.example.test/two', url: 'https://a.example.test/two' },
      ],
    });
    expect(loadWorkspaceTabs(WORKSPACE_B)?.tabs.map((item) => item.url)).toEqual(['https://b.example.test/']);
    expect(loadWorkspaceTabs('C:\\Projects\\Gamma')).toBeNull();
  });

  it('persists only HTTP(S) shells and drops blank tabs', () => {
    saveWorkspaceTabs(WORKSPACE_A, [
      tab(0, 'https://safe.example.test/'),
      { ...tab(1, 'about:blank'), initialUrl: 'file:///C:/secret.txt' },
      { ...tab(2, ''), initialUrl: '' },
    ], 0);
    const snapshot = loadWorkspaceTabs(WORKSPACE_A);
    expect(snapshot?.tabs).toHaveLength(1);
    expect(snapshot?.tabs[0].url).toBe('https://safe.example.test/');
  });

  it('clears the key when every tab is blank and clamps the active index', () => {
    saveWorkspaceTabs(WORKSPACE_A, [tab(0, 'https://one.example.test/'), tab(1, 'https://two.example.test/')], 1);
    expect(loadWorkspaceTabs(WORKSPACE_A)?.activeIndex).toBe(1);
    saveWorkspaceTabs(WORKSPACE_A, [{ ...tab(0, ''), initialUrl: '', url: '' }], 0);
    expect(loadWorkspaceTabs(WORKSPACE_A)).toBeNull();
    clearWorkspaceTabs(WORKSPACE_A);
  });

  it('caps the stored snapshot at the panel tab ceiling', () => {
    saveWorkspaceTabs(
      WORKSPACE_A,
      Array.from({ length: MAX_PERSISTED_BROWSER_TABS + 5 }, (_, index) => tab(index, `https://site-${index}.example.test/`)),
      0,
    );
    expect(loadWorkspaceTabs(WORKSPACE_A)?.tabs).toHaveLength(MAX_PERSISTED_BROWSER_TABS);
  });

  it('ignores corrupt stored payloads instead of throwing', () => {
    localStorage.setItem(`atlas.browser.tabs.v1:${encodeURIComponent('c:/projects/alpha')}`, '{not json');
    expect(() => loadWorkspaceTabs(WORKSPACE_A)).not.toThrow();
    expect(loadWorkspaceTabs(WORKSPACE_A)).toBeNull();
  });

  it('round-trips per-tab viewports and clamps free-size values', () => {
    saveWorkspaceTabs(WORKSPACE_A, [
      { ...tab(0, 'https://one.example.test/'), viewport: { id: 'phone' } },
      { ...tab(1, 'https://two.example.test/'), viewport: { id: 'custom', width: 0, height: 9000 } },
      { ...tab(2, 'https://three.example.test/'), viewport: { id: 'bogus', width: 1, height: 1 } },
    ], 1);
    const tabs = loadWorkspaceTabs(WORKSPACE_A)?.tabs ?? [];
    expect(tabs[0].viewport).toEqual({ id: 'phone' });
    expect(tabs[1].viewport).toEqual({ id: 'custom', width: 320, height: 4096 });
    expect(tabs[2].viewport).toBeUndefined();
  });
});
