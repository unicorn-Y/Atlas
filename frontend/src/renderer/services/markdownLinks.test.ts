import { describe, expect, it } from 'vitest';
import { classifyMarkdownLink, safeMarkdownImageSource, splitMarkdownDestination } from './markdownLinks';

describe('splitMarkdownDestination', () => {
  it('keeps the location and pulls an optional title out of a markdown target', () => {
    expect(splitMarkdownDestination('https://example.com/a "说明"')).toEqual({ value: 'https://example.com/a', title: '说明' });
    expect(splitMarkdownDestination('https://example.com/a')).toEqual({ value: 'https://example.com/a', title: undefined });
  });
});

describe('classifyMarkdownLink', () => {
  it('normalizes absolute HTTP(S) links', () => {
    expect(classifyMarkdownLink('https://example.com/docs?q=1')).toEqual({ kind: 'external', href: 'https://example.com/docs?q=1' });
    expect(classifyMarkdownLink('http://example.com')).toEqual({ kind: 'external', href: 'http://example.com/' });
  });

  it('treats fragment-only targets as plain text', () => {
    expect(classifyMarkdownLink('#footnote-1')).toEqual({ kind: 'fragment' });
  });

  it.each([
    'javascript:alert(1)',
    'vbscript:msgbox(1)',
    'data:text/html;base64,PHNjcmlwdD4=',
    'blob:https://example.com/abc',
    'file:///C:/Windows/System32/calc.exe',
    'mailto:someone@example.com',
    './relative.md',
    'docs/guide.md',
    '/etc/passwd',
    'C:\\Windows\\win.ini',
    '\\\\server\\share',
  ])('rejects %s', (target) => {
    expect(classifyMarkdownLink(target)).toEqual({ kind: 'rejected' });
  });

  it('rejects absolute URLs that carry credentials', () => {
    expect(classifyMarkdownLink('https://user:secret@example.com/')).toEqual({ kind: 'rejected' });
  });
});

describe('safeMarkdownImageSource', () => {
  it('allows only absolute HTTP(S) images', () => {
    expect(safeMarkdownImageSource('https://example.com/p.png')).toBe('https://example.com/p.png');
    expect(safeMarkdownImageSource('http://example.com/p.png')).toBe('http://example.com/p.png');
  });

  it('refuses data, file and relative image sources', () => {
    expect(safeMarkdownImageSource('data:image/png;base64,AAAA')).toBeNull();
    expect(safeMarkdownImageSource('file:///C:/secret.png')).toBeNull();
    expect(safeMarkdownImageSource('./local.png')).toBeNull();
  });
});