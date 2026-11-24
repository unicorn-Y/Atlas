import { describe, expect, it } from 'vitest';
import { findMatches, lineAt, lineNumberAt } from './search';

const TEXT = 'first line\nSecond LINE\nthird line\n';

describe('terminal search', () => {
  it('finds case-insensitive matches with their line numbers', () => {
    const matches = findMatches(TEXT, 'line');
    expect(matches).toHaveLength(3);
    expect(matches.map((match) => match.line)).toEqual([0, 1, 2]);
    expect(matches[1].text).toBe('Second LINE');
  });

  it('returns every occurrence on one line but caps the limit', () => {
    const matches = findMatches('aaaa\naaaa', 'aa', 3);
    expect(matches).toHaveLength(3);
    expect(matches.map((match) => match.line)).toEqual([0, 0, 1]);
    const limited = findMatches('aaaa', 'a', 2);
    expect(limited).toHaveLength(2);
    expect(limited.map((match) => match.index)).toEqual([0, 1]);
  });

  it('treats an empty or whitespace query as no search', () => {
    expect(findMatches(TEXT, '')).toEqual([]);
    expect(findMatches(TEXT, '   ')).toEqual([]);
  });

  it('computes line numbers and trims the snippet to its own line', () => {
    expect(lineNumberAt(TEXT, 0)).toBe(0);
    expect(lineNumberAt(TEXT, TEXT.indexOf('third') + 1)).toBe(2);
    expect(lineAt(TEXT, TEXT.indexOf('Second'))).toBe('Second LINE');
    expect(lineAt(TEXT, TEXT.length)).toBe('');
  });
});