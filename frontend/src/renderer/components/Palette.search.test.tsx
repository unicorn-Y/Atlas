import { afterEach, describe, expect, it } from 'vitest';
import { paletteHistoryKey, parsePaletteQuery, readPaletteSearchHistory, rememberPaletteSearch } from './Palette';

const keys: string[] = [];
const storage = {
  getItem(key: string) { return values.get(key) ?? null; },
  setItem(key: string, value: string) { keys.push(key); values.set(key, value); },
  removeItem(key: string) { values.delete(key); },
};
const values = new Map<string, string>();

afterEach(() => { values.clear(); keys.length = 0; });

describe('command center query parsing and history', () => {
  it('supports command, conversation and workspace scopes while leaving unprefixed queries global', () => {
    expect(parsePaletteQuery('> settings')).toEqual({ query: 'settings', scope: 'commands' });
    expect(parsePaletteQuery('# deploy')).toEqual({ query: 'deploy', scope: 'conversations' });
    expect(parsePaletteQuery('@ frontend')).toEqual({ query: 'frontend', scope: 'workspaces' });
    expect(parsePaletteQuery('  profile ')).toEqual({ query: 'profile', scope: 'all' });
  });

  it('isolates search history per workspace while keeping a separate global bucket', () => {
    const first = paletteHistoryKey('C:\\work\\alpha');
    const second = paletteHistoryKey('C:\\work\\beta');
    expect(first).not.toBe(second);
    expect(first).not.toBe(paletteHistoryKey());
    rememberPaletteSearch('alpha query', storage, first);
    rememberPaletteSearch('beta query', storage, second);
    rememberPaletteSearch('global query', storage, paletteHistoryKey());
    expect(readPaletteSearchHistory(storage, first)).toEqual(['alpha query']);
    expect(readPaletteSearchHistory(storage, second)).toEqual(['beta query']);
    expect(readPaletteSearchHistory(storage, paletteHistoryKey())).toEqual(['global query']);
  });

  it('deduplicates recent searches, keeps the latest first and caps at twenty', () => {
    rememberPaletteSearch('profile', storage, 'history');
    rememberPaletteSearch('deploy', storage, 'history');
    rememberPaletteSearch('PROFILE', storage, 'history');
    expect(readPaletteSearchHistory(storage, 'history')).toEqual(['PROFILE', 'deploy']);
    for (let index = 0; index < 24; index += 1) rememberPaletteSearch(`query ${index}`, storage, 'history');
    expect(readPaletteSearchHistory(storage, 'history')).toHaveLength(20);
    expect(readPaletteSearchHistory(storage, 'history')[0]).toBe('query 23');
  });
});
