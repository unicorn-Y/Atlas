/**
 * Client-side projection of `::visualize` references from assistant Markdown.
 *
 * The backend owns the authoritative parser (`core/atlas/genui/references.py`);
 * this mirror keeps streaming messages responsive without a round-trip.  Keep
 * the two implementations behaviourally aligned: code fences and inline code
 * stay literal, a directive becomes `pending` while the message streams, and a
 * settled malformed directive becomes `invalid` instead of showing raw JSON.
 */

export interface GenUiReference {
  path: string;
  title?: string;
  mode?: 'wide';
}

export type GenUiPart =
  | { kind: 'text'; text: string }
  | { kind: 'ui'; reference: GenUiReference; offset: number }
  | { kind: 'pending'; offset: number }
  | { kind: 'invalid'; offset: number };

const DIRECTIVE = /::visualize(?=[\s{])/gi;
const FILENAME = /^[a-z0-9]+(?:-[a-z0-9]+)*\.html$/;
const ABSOLUTE = /^(?:\/|[A-Za-z]:[\\/]|\\\\)/;

export function isAbsoluteGenUiPath(value: string): boolean {
  return ABSOLUTE.test(value);
}

export function validateGenUiReference(value: unknown): GenUiReference | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const payload = value as Record<string, unknown>;
  if (Object.keys(payload).some((key) => !['path', 'title', 'mode'].includes(key))) return null;
  const rawPath = payload.path;
  if (typeof rawPath !== 'string') return null;
  const path = rawPath.trim();
  if (!path || path.length > 4096 || /[\0\r\n]/.test(path) || !isAbsoluteGenUiPath(path)) return null;
  const segments = path.split(/[\\/]/);
  if (segments.includes('..')) return null;
  const filename = segments[segments.length - 1] ?? '';
  if (!FILENAME.test(filename)) return null;
  const rawTitle = typeof payload.title === 'string' ? payload.title.trim().slice(0, 250) : '';
  const title = rawTitle || undefined;
  if (payload.mode !== undefined && payload.mode !== 'wide') return null;
  return { path, ...(title ? { title } : {}), ...(payload.mode === 'wide' ? { mode: 'wide' as const } : {}) };
}

interface CodeRange { start: number; end: number }

function markdownCodeRanges(text: string): CodeRange[] {
  const ranges: CodeRange[] = [];
  let fenceStart: number | null = null;
  let fenceChar = '';
  let lineStart = 0;
  for (const line of text.split(/(?<=\n)/)) {
    const stripped = line.trimStart();
    const fence = /^(`{3,}|~{3,})/.exec(stripped);
    if (fenceStart === null) {
      if (fence) {
        fenceStart = lineStart;
        fenceChar = fence[1][0];
      }
    } else if (fence && stripped.startsWith(fenceChar.repeat(3))) {
      ranges.push({ start: fenceStart, end: lineStart + line.length });
      fenceStart = null;
      fenceChar = '';
    }
    lineStart += line.length;
  }
  if (fenceStart !== null) ranges.push({ start: fenceStart, end: text.length });

  for (const match of text.matchAll(/`+[^\n`]*`+/g)) {
    const start = match.index ?? 0;
    if (ranges.some((range) => start >= range.start && start < range.end)) continue;
    ranges.push({ start, end: start + match[0].length });
  }
  return ranges.sort((left, right) => left.start - right.start);
}

function inside(ranges: CodeRange[], index: number): boolean {
  return ranges.some((range) => index >= range.start && index < range.end);
}

function scanJsonObject(text: string, start: number): number | null {
  if (text[start] !== '{') return null;
  let depth = 0;
  let inString = false;
  let escaped = false;
  for (let index = start; index < text.length; index += 1) {
    const char = text[index];
    if (inString) {
      if (escaped) escaped = false;
      else if (char === '\\') escaped = true;
      else if (char === '"') inString = false;
      continue;
    }
    if (char === '"') inString = true;
    else if (char === '{') depth += 1;
    else if (char === '}') {
      depth -= 1;
      if (depth === 0) return index + 1;
    }
  }
  return null;
}

interface DirectiveMatch {
  start: number;
  end: number;
  payload: unknown;
  decoded: boolean;
}

function directives(text: string): { matches: DirectiveMatch[]; pendingTail: number | null } {
  const ranges = markdownCodeRanges(text);
  const matches: DirectiveMatch[] = [];
  let pendingTail: number | null = null;
  for (const match of text.matchAll(DIRECTIVE)) {
    const start = match.index ?? 0;
    if (inside(ranges, start)) continue;
    let cursor = start + match[0].length;
    while (cursor < text.length && (text[cursor] === ' ' || text[cursor] === '\t' || text[cursor] === '\r' || text[cursor] === '\n')) cursor += 1;
    if (text[cursor] !== '{') {
      pendingTail = start;
      continue;
    }
    const end = scanJsonObject(text, cursor);
    if (end === null) {
      pendingTail = start;
      continue;
    }
    try {
      matches.push({ start, end, payload: JSON.parse(text.slice(cursor, end)), decoded: true });
    } catch {
      matches.push({ start, end, payload: null, decoded: false });
    }
  }
  return { matches, pendingTail };
}

export function projectGenUiReferences(text: string, completed = true): GenUiPart[] {
  const { matches, pendingTail } = directives(text);
  const parts: GenUiPart[] = [];
  let cursor = 0;
  for (const match of matches) {
    if (match.start < cursor) continue;
    if (match.start > cursor) parts.push({ kind: 'text', text: text.slice(cursor, match.start) });
    cursor = match.end;
    if (!completed) {
      parts.push({ kind: 'pending', offset: match.start });
      continue;
    }
    const reference = match.decoded ? validateGenUiReference(match.payload) : null;
    if (reference) parts.push({ kind: 'ui', reference, offset: match.start });
    else parts.push({ kind: 'invalid', offset: match.start });
  }
  const pendingAtTail = !completed && pendingTail !== null && pendingTail >= cursor;
  const tail = text.slice(cursor, pendingAtTail ? pendingTail ?? text.length : text.length);
  if (tail) parts.push({ kind: 'text', text: tail });
  else if (!parts.length) parts.push({ kind: 'text', text: '' });
  if (pendingAtTail) parts.push({ kind: 'pending', offset: pendingTail ?? 0 });
  return parts;
}

export function stripGenUiReferences(text: string, completed = true): string {
  return projectGenUiReferences(text, completed)
    .filter((part): part is Extract<GenUiPart, { kind: 'text' }> => part.kind === 'text')
    .map((part) => part.text)
    .join('')
    .trim();
}

export function hasGenUiReference(text: string): boolean {
  return text.toLowerCase().includes('::visualize');
}

/** One card per source file even when the model repeats the same reference. */
export function collectGenUiReferences(text: string, completed = true): GenUiReference[] {
  const seen = new Set<string>();
  const references: GenUiReference[] = [];
  for (const part of projectGenUiReferences(text, completed)) {
    if (part.kind !== 'ui' || seen.has(part.reference.path)) continue;
    seen.add(part.reference.path);
    references.push(part.reference);
  }
  return references;
}

/** Canvas widgets may publish a raw path or a JSON reference as their content. */
export function visualizeReferenceFromCanvas(content: string): GenUiReference | null {
  const trimmed = content.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith('{')) {
    try {
      return validateGenUiReference(JSON.parse(trimmed));
    } catch {
      return null;
    }
  }
  return validateGenUiReference({ path: trimmed });
}
