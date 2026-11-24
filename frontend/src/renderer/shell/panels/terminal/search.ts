/** Plain-text search over the terminal mirror (ANSI already stripped). */

export interface TerminalMatch {
  /** Character offset in the searched text. */
  index: number;
  /** Zero-based line number, for scrolling. */
  line: number;
  /** The full line containing the match, trimmed for the results list. */
  text: string;
}

export function lineNumberAt(text: string, index: number): number {
  let line = 0;
  for (let cursor = 0; cursor < index && cursor < text.length; cursor += 1) {
    if (text[cursor] === '\n') line += 1;
  }
  return line;
}

export function lineAt(text: string, index: number): string {
  const start = text.lastIndexOf('\n', Math.max(0, index - 1)) + 1;
  const end = text.indexOf('\n', index);
  return text.slice(start, end < 0 ? text.length : end).replace(/\r/g, '');
}

/**
 * Case-insensitive search returning at most `limit` hits. Empty/whitespace
 * queries match nothing (a bare space should not highlight the whole scrollback).
 */
export function findMatches(text: string, query: string, limit = 50): TerminalMatch[] {
  const needle = query.trim().toLocaleLowerCase();
  if (!needle || !text) return [];
  const haystack = text.toLocaleLowerCase();
  const matches: TerminalMatch[] = [];
  let from = 0;
  while (matches.length < limit) {
    const index = haystack.indexOf(needle, from);
    if (index < 0) break;
    matches.push({ index, line: lineNumberAt(text, index), text: lineAt(text, index).slice(0, 300) });
    from = index + needle.length;
  }
  return matches;
}