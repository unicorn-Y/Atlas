import { describe, expect, it } from 'vitest';
import {
  collectGenUiReferences,
  projectGenUiReferences,
  stripGenUiReferences,
  validateGenUiReference,
  visualizeReferenceFromCanvas,
} from './references';

const PATH = 'C:\\work\\.atlas\\visualize\\demo-chart.html';

function directive(payload: Record<string, unknown>): string {
  return `::visualize${JSON.stringify(payload)}`;
}

describe('Gen UI reference projection', () => {
  it('splits prose and a valid reference', () => {
    const parts = projectGenUiReferences(`Before\n${directive({ path: PATH, title: 'Demo', mode: 'wide' })}\nAfter`);
    expect(parts.map((part) => part.kind)).toEqual(['text', 'ui', 'text']);
    const ui = parts[1];
    if (ui.kind !== 'ui') throw new Error('expected ui part');
    expect(ui.reference).toEqual({ path: PATH, title: 'Demo', mode: 'wide' });
    expect(stripGenUiReferences(`Before\n${directive({ path: PATH })}\nAfter`)).toBe('Before\n\nAfter');
  });

  it('keeps fenced and inline examples as text', () => {
    const fenced = `\`\`\`text\n${directive({ path: PATH })}\n\`\`\`\n${directive({ path: PATH })}`;
    expect(projectGenUiReferences(fenced).map((part) => part.kind)).toEqual(['text', 'ui']);
    const inline = `Use \`${directive({ path: PATH })}\` literally.`;
    expect(projectGenUiReferences(inline).map((part) => part.kind)).toEqual(['text']);
    expect(stripGenUiReferences(inline)).toContain('::visualize');
  });

  it('renders streaming directives as pending and hides partial JSON', () => {
    const parts = projectGenUiReferences(`Intro\n${directive({ path: PATH })}`, false);
    expect(parts.map((part) => part.kind)).toEqual(['text', 'pending']);
    const partial = 'Intro\n::visualize{"path": "C:\\\\work\\\\partial';
    const partialParts = projectGenUiReferences(partial, false);
    expect(partialParts.map((part) => part.kind)).toEqual(['text', 'pending']);
    expect(stripGenUiReferences(partial, false)).toBe('Intro');
  });

  it('flags malformed references after completion', () => {
    expect(projectGenUiReferences(directive({ path: 'relative.html' })).map((part) => part.kind)).toEqual(['invalid']);
    expect(projectGenUiReferences(directive({ path: PATH, extra: true })).map((part) => part.kind)).toEqual(['invalid']);
    expect(projectGenUiReferences('::visualize{not-json}').map((part) => part.kind)).toEqual(['invalid']);
  });

  it('validates path shape independently', () => {
    expect(validateGenUiReference({ path: PATH })).toEqual({ path: PATH });
    expect(validateGenUiReference({ path: 'C:\\work\\..\\escape.html' })).toBeNull();
    expect(validateGenUiReference({ path: 'C:\\work\\Bad_Name.html' })).toBeNull();
    expect(validateGenUiReference({ path: PATH, mode: 'full' })).toBeNull();
  });

  it('deduplicates repeated references to the same source file', () => {
    const text = `${directive({ path: PATH })}\n${directive({ path: PATH, title: 'Again' })}\n${directive({ path: 'C:\\work\\other.html' })}`;
    expect(collectGenUiReferences(text).map((reference) => reference.path)).toEqual([PATH, 'C:\\work\\other.html']);
  });

  it('parses canvas widgets published as a path or JSON', () => {
    expect(visualizeReferenceFromCanvas(PATH)).toEqual({ path: PATH });
    expect(visualizeReferenceFromCanvas(JSON.stringify({ path: PATH, title: 'Canvas' }))).toEqual({ path: PATH, title: 'Canvas' });
    expect(visualizeReferenceFromCanvas('not a path')).toBeNull();
  });
});
