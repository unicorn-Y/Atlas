import { describe, expect, it } from 'vitest';
import {
  DEFAULT_PAGE_LINES,
  MAX_PAGE_LINES,
  clampPageLines,
  formatLineNumber,
  gutterWidth,
  lastLineLoaded,
  lineCountOf,
  lineWindow,
  loadedPages,
  linesOf,
  pageIndexForLine,
  pageWindow,
  paginateText,
  textOfPages,
} from './lines';

describe('paging math', () => {
  it('counts lines including a trailing empty line', () => {
    expect(lineCountOf('')).toBe(0);
    expect(lineCountOf('a')).toBe(1);
    expect(lineCountOf('a\nb')).toBe(2);
    expect(lineCountOf('a\nb\n')).toBe(3);
  });

  it('splits text into pages with 1-based offsets and page-local line counts', () => {
    expect(paginateText('a\nb\nc', 2)).toEqual([
      { offset: 1, text: 'a\nb', lines: 2 },
      { offset: 3, text: 'c', lines: 1 },
    ]);
    expect(paginateText('a\nb\n', 2)).toEqual([
      { offset: 1, text: 'a\nb', lines: 2 },
      { offset: 3, text: '', lines: 1 },
    ]);
    expect(paginateText('only', 10)).toEqual([{ offset: 1, text: 'only', lines: 1 }]);
    expect(paginateText('', 10)).toEqual([]);
  });

  it('reconstructs the original text from its pages', () => {
    const text = 'one\ntwo\nthree\nfour\nfive';
    expect(textOfPages(paginateText(text, 2))).toBe(text);
    expect(textOfPages(paginateText('a\nb\n', 1))).toBe('a\nb\n');
  });

  it('clamps page sizes and handles empty pages distinctly from one empty line', () => {
    expect(clampPageLines(0)).toBe(DEFAULT_PAGE_LINES);
    expect(clampPageLines(Number.NaN)).toBe(DEFAULT_PAGE_LINES);
    expect(clampPageLines(2.9)).toBe(2);
    expect(clampPageLines(1_000_000)).toBe(MAX_PAGE_LINES);
    expect(linesOf({ offset: 1, text: '', lines: 0 })).toEqual([]);
    expect(linesOf({ offset: 1, text: '', lines: 1 })).toEqual(['']);
  });

  it('finds the page that holds a line', () => {
    expect(pageIndexForLine(1, 2)).toBe(0);
    expect(pageIndexForLine(2, 2)).toBe(0);
    expect(pageIndexForLine(3, 2)).toBe(1);
    expect(pageIndexForLine(0, 2)).toBe(0);
    expect(pageIndexForLine(401, 400)).toBe(1);
  });

  it('computes clamped page windows including short final pages', () => {
    expect(pageWindow(0, 0, 4)).toEqual({ offset: 1, lines: 0 });
    expect(pageWindow(10, 0, 4)).toEqual({ offset: 1, lines: 4 });
    expect(pageWindow(10, 2, 4)).toEqual({ offset: 9, lines: 2 });
    expect(pageWindow(10, 3, 4)).toEqual({ offset: 11, lines: 0 });
  });
});

describe('line-window math', () => {
  it('clamps the highlight window at both file edges', () => {
    expect(lineWindow(10, 5, 2)).toEqual({ first: 3, last: 7 });
    expect(lineWindow(10, 1, 2)).toEqual({ first: 1, last: 3 });
    expect(lineWindow(10, 10, 5)).toEqual({ first: 5, last: 10 });
    expect(lineWindow(10, 99, 2)).toEqual({ first: 8, last: 10 });
    expect(lineWindow(0, 5, 2)).toEqual({ first: 0, last: 0 });
  });

  it('formats a stable line-number gutter', () => {
    expect(gutterWidth(0)).toBe(1);
    expect(gutterWidth(9)).toBe(1);
    expect(gutterWidth(10)).toBe(2);
    expect(gutterWidth(12_345)).toBe(5);
    expect(formatLineNumber(7, 3)).toBe('  7');
    expect(formatLineNumber(1234, 4)).toBe('1234');
  });

  it('orders loaded pages and finds the loaded prefix end', () => {
    const pages = loadedPages({
      5: { offset: 5, text: 'e\nf', lines: 2 },
      1: { offset: 1, text: 'a\nb\nc\nd', lines: 4 },
    });
    expect(pages.map((page) => page.offset)).toEqual([1, 5]);
    expect(lastLineLoaded(pages)).toBe(6);
    expect(lastLineLoaded([])).toBe(0);
  });
});