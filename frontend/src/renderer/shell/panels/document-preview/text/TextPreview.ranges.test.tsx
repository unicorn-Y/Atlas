import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { TextPreview } from './TextPreview';
import { textPreviewDefinition } from './index';

describe('TextPreview multiple line ranges', () => {
  it('highlights every line in each 1-based range', () => {
    const html = renderToStaticMarkup(<TextPreview path="notes.txt" definition={textPreviewDefinition()}
      content={{ kind: 'text', text: 'one\ntwo\nthree\nfour\nfive\nsix' }} pageLines={10}
      lineRanges={[{ start: 2, end: 3 }, { start: 5, end: 6 }]} />);

    for (const line of [2, 3, 5, 6]) {
      const row = html.match(new RegExp(`<div[^>]*data-textpreview-row="${line}"[^>]*>`));
      expect(row?.[0]).toContain('bg-brand-soft');
    }
    for (const line of [1, 4]) {
      const row = html.match(new RegExp(`<div[^>]*data-textpreview-row="${line}"[^>]*>`));
      expect(row?.[0]).not.toContain('bg-brand-soft');
    }
  });
});
