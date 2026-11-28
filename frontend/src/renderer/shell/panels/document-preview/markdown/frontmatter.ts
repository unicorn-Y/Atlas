import { t } from '../../../../services/i18n';
/**
 * 前导 YAML frontmatter 的拆分与一个极小的 YAML 子集解析器。
 *
 * 只支持 Markdown 文档里常见的一层结构：
 * - 标量（普通文本、单/双引号、数字、布尔、null 一律按文本展示）；
 * - 数组（块状 `- item` 或内联 `[a, b]`）；
 * - 一层嵌套映射（`author:\n  name: x`）。
 *
 * 超出子集、tab 缩进、引号/括号未闭合、重复键都会返回 `ok: false`，由界面退回
 * 逐字展示原始 frontmatter —— 不猜、不静默吞掉错误。
 *
 * 这里刻意不引入 `yaml` 依赖：Phase 1 没有新增依赖的许可。
 */

/** 前导 frontmatter 拆分结果。 */
export interface FrontmatterSplit {
  /** 两个分隔符之间的原始 YAML。 */
  readonly source: string;
  /** 闭合分隔符之后的 Markdown 正文。 */
  readonly body: string;
}

/** 嵌套映射里的一项。 */
export interface FrontmatterEntry {
  readonly key: string;
  readonly value: string;
}

/** 一个字段的值。 */
export type FrontmatterValue =
  | { readonly kind: 'scalar'; readonly value: string }
  | { readonly kind: 'list'; readonly items: readonly string[] }
  | { readonly kind: 'map'; readonly entries: readonly FrontmatterEntry[] };

/** 顶层的 frontmatter 字段。 */
export interface FrontmatterField {
  readonly key: string;
  readonly value: FrontmatterValue;
}

/** 解析结果；失败时附行号与原因。 */
export type FrontmatterParse =
  | { readonly ok: true; readonly fields: readonly FrontmatterField[] }
  | { readonly ok: false; readonly reason: string };

// 只有第一行（可选 BOM）的 `---` 才算开头；块在第一个 `---` 或 `...` 行结束。
// `??` 让空块能在下一行闭合。
const FRONTMATTER = /^\uFEFF?---[ \t]*\r?\n(?:([\s\S]*?)\r?\n)??(?:---|\.\.\.)[ \t]*(?:\r?\n|$)/u;

/**
 * 拆出 Markdown 文本的前导 frontmatter（不解析 YAML）。
 * @param text - Markdown 源；未闭合的块不算 frontmatter。
 * @returns frontmatter 源与剩余正文；没有 frontmatter 时为 undefined。
 */
export function splitFrontmatter(text: string): FrontmatterSplit | undefined {
  const match = FRONTMATTER.exec(text);
  if (match === null) return undefined;
  return { source: match[1] ?? '', body: text.slice(match[0].length) };
}

interface SourceLine {
  readonly number: number;
  readonly indent: number;
  readonly content: string;
  readonly blank: boolean;
  readonly comment: boolean;
}

interface AtomicResult {
  readonly value: string;
}

type Atomic = { readonly ok: true } & AtomicResult | { readonly ok: false; readonly reason: string };
type Scalar = { readonly ok: true; readonly value: string; readonly items?: readonly string[] } | { readonly ok: false; readonly reason: string };
type Entry = { readonly key: string; readonly value: string | undefined };
type ParseFailure = { readonly ok: false; readonly reason: string };

function failure(reason: string): ParseFailure {
  return { ok: false, reason };
}

/**
 * 切行并检查缩进。
 * @param source - frontmatter 源。
 * @returns 行模型，或带行号的错误。
 */
function readLines(source: string): SourceLine[] | string {
  const normalized = source.replace(/^\uFEFF/u, '').replace(/\r\n?/gu, '\n');
  const rawLines = normalized.split('\n');
  const lines: SourceLine[] = [];
  for (let index = 0; index < rawLines.length; index += 1) {
    const text = rawLines[index] ?? '';
    const leading = /^[ \t]*/u.exec(text)?.[0] ?? '';
    if (leading.includes('\t')) return t(`第 ${index + 1} 行：缩进里不允许制表符`);
    const content = text.slice(leading.length);
    lines.push({
      number: index + 1,
      indent: leading.length,
      content,
      blank: content.trim().length === 0,
      comment: content.startsWith('#'),
    });
  }
  return lines;
}

/** 行内注释（`#` 前有空白，且不在引号内）的剥离。 */
function stripInlineComment(value: string): string {
  let quote: '"' | "'" | undefined;
  for (let index = 0; index < value.length; index += 1) {
    const char = value[index] as string;
    if (quote === '"') {
      if (char === '\\') { index += 1; continue; }
      if (char === '"') quote = undefined;
      continue;
    }
    if (quote === "'") {
      if (char === "'" && value[index + 1] === "'") { index += 1; continue; }
      if (char === "'") quote = undefined;
      continue;
    }
    if (char === '"' || char === "'") { quote = char; continue; }
    if (char === '#' && (index === 0 || /\s/u.test(value[index - 1] ?? ''))) return value.slice(0, index);
  }
  return value;
}

function parseDoubleQuoted(value: string, line: number): Atomic {
  let result = '';
  let index = 1;
  const escapes: Readonly<Record<string, string>> = { n: '\n', t: '\t', r: '\r', '"': '"', '\\': '\\' };
  while (index < value.length) {
    const char = value[index] as string;
    if (char === '\\') {
      const next = value[index + 1];
      if (next === undefined) return failure(t(`第 ${line} 行：转义符后没有内容`));
      result += escapes[next] ?? next;
      index += 2;
      continue;
    }
    if (char === '"') {
      if (value.slice(index + 1).trim().length > 0) return failure(t(`第 ${line} 行：双引号后还有多余内容`));
      return { ok: true, value: result };
    }
    result += char;
    index += 1;
  }
  return failure(t(`第 ${line} 行：双引号没有闭合`));
}

function parseSingleQuoted(value: string, line: number): Atomic {
  let result = '';
  let index = 1;
  while (index < value.length) {
    const char = value[index] as string;
    if (char === "'") {
      if (value[index + 1] === "'") { result += "'"; index += 2; continue; }
      if (value.slice(index + 1).trim().length > 0) return failure(t(`第 ${line} 行：单引号后还有多余内容`));
      return { ok: true, value: result };
    }
    result += char;
    index += 1;
  }
  return failure(t(`第 ${line} 行：单引号没有闭合`));
}

/** 解析一个标量（不处理数组）。 */
function parseAtomic(raw: string, line: number): Atomic {
  const value = stripInlineComment(raw).trim();
  if (value.length === 0) return { ok: true, value: '' };
  if (value.startsWith('"')) return parseDoubleQuoted(value, line);
  if (value.startsWith("'")) return parseSingleQuoted(value, line);
  return { ok: true, value };
}

/** 解析内联 `[a, b]`；引号里的逗号不切分。 */
function parseInlineList(value: string, line: number): Scalar {
  if (!value.endsWith(']')) return failure(t(`第 ${line} 行：内联数组没有闭合`));
  const inner = value.slice(1, -1);
  if (inner.trim().length === 0) return { ok: true, value: '', items: [] };
  const rawItems: string[] = [];
  let current = '';
  let quote: '"' | "'" | undefined;
  for (let index = 0; index < inner.length; index += 1) {
    const char = inner[index] as string;
    if (quote === '"') {
      current += char;
      if (char === '\\' && index + 1 < inner.length) { current += inner[index + 1]; index += 1; }
      else if (char === '"') quote = undefined;
      continue;
    }
    if (quote === "'") {
      current += char;
      if (char === "'" && inner[index + 1] === "'") { current += "'"; index += 1; }
      else if (char === "'") quote = undefined;
      continue;
    }
    if (char === '"' || char === "'") { quote = char; current += char; continue; }
    if (char === ',') { rawItems.push(current); current = ''; continue; }
    current += char;
  }
  if (quote !== undefined) return failure(t(`第 ${line} 行：内联数组里有未闭合的引号`));
  rawItems.push(current);
  const items: string[] = [];
  for (const rawItem of rawItems) {
    if (rawItem.trim().length === 0) return failure(t(`第 ${line} 行：内联数组里有空项`));
    const item = parseAtomic(rawItem, line);
    if (!item.ok) return item;
    items.push(item.value);
  }
  return { ok: true, value: items.join('\n'), items };
}

/** 解析值：内联数组或标量。 */
function parseScalar(raw: string, line: number): Scalar {
  const value = stripInlineComment(raw).trim();
  if (value.startsWith('[')) return parseInlineList(value, line);
  return parseAtomic(value, line);
}

/** 解析 `键: 值` 行；值缺失（含只有注释）时返回 undefined。 */
function parseEntry(content: string, line: number): { readonly ok: true; readonly entry: Entry } | ParseFailure {
  const match = /^([^\s:#][^:]*?)\s*:(?:\s+(.*))?$/u.exec(content);
  if (match === null) return failure(t(`第 ${line} 行：不是 "键: 值" 形式`));
  const key = (match[1] ?? '').trim();
  if (key.length === 0) return failure(t(`第 ${line} 行：键不能为空`));
  const raw = match[2];
  const cleaned = raw === undefined ? '' : stripInlineComment(raw).trim();
  return { ok: true, entry: { key, value: cleaned.length === 0 ? undefined : raw } };
}

/**
 * 解析 frontmatter 源。
 * @param source - 两个分隔符之间的 YAML。
 * @returns 顶层字段，或带行号的失败原因。
 */
export function parseFrontmatter(source: string): FrontmatterParse {
  const lines = readLines(source);
  if (typeof lines === 'string') return failure(lines);
  const fields: FrontmatterField[] = [];
  const keys = new Set<string>();
  const skipTrivia = (from: number): number => {
    let index = from;
    while (index < lines.length && (lines[index]?.blank === true || lines[index]?.comment === true)) index += 1;
    return index;
  };

  let cursor = skipTrivia(0);
  if (cursor >= lines.length) return { ok: true, fields: [] };
  const baseIndent = lines[cursor]?.indent ?? 0;

  while (cursor < lines.length) {
    const line = lines[cursor];
    if (line === undefined) break;
    if (line.blank || line.comment) { cursor += 1; continue; }
    if (line.indent !== baseIndent) {
      return failure(t(`第 ${line.number} 行：缩进不属于任何字段`));
    }
    const parsedEntry = parseEntry(line.content, line.number);
    if (!parsedEntry.ok) return parsedEntry;
    const { entry } = parsedEntry;
    if (keys.has(entry.key)) return failure(t(`第 ${line.number} 行：重复的键 "${entry.key}"`));
    keys.add(entry.key);

    const next = skipTrivia(cursor + 1);
    if (entry.value === undefined && next < lines.length && (lines[next]?.indent ?? 0) > baseIndent) {
      const childIndent = lines[next]?.indent ?? 0;
      const child = lines[next] as SourceLine;

      // 块状数组
      if (/^-(?:\s+(.*))?$/u.test(child.content)) {
        const items: string[] = [];
        let index = next;
        while (index < lines.length) {
          const itemLine = lines[index] as SourceLine;
          if (itemLine.blank) { index += 1; continue; }
          if (itemLine.indent < childIndent) break;
          if (itemLine.indent > childIndent) return failure(t(`第 ${itemLine.number} 行：数组只支持一层`));
          if (itemLine.comment) { index += 1; continue; }
          const itemMatch = /^-(?:\s+(.*))?$/u.exec(itemLine.content);
          if (itemMatch === null) return failure(t(`第 ${itemLine.number} 行：数组项格式无效`));
          const item = parseScalar(itemMatch[1] ?? '', itemLine.number);
          if (!item.ok) return item;
          items.push(item.value);
          index += 1;
        }
        fields.push({ key: entry.key, value: { kind: 'list', items } });
        cursor = index;
        continue;
      }

      // 一层嵌套映射
      const childEntry = parseEntry(child.content, child.number);
      if (!childEntry.ok) return failure(t(`第 ${child.number} 行：不支持的嵌套结构`));
      const entries: FrontmatterEntry[] = [];
      const childKeys = new Set<string>();
      let index = next;
      while (index < lines.length) {
        const childLine = lines[index] as SourceLine;
        if (childLine.blank) { index += 1; continue; }
        if (childLine.indent < childIndent) break;
        if (childLine.indent > childIndent) return failure(t(`第 ${childLine.number} 行：只支持一层嵌套`));
        if (childLine.comment) { index += 1; continue; }
        const pair = parseEntry(childLine.content, childLine.number);
        if (!pair.ok) return failure(t(`第 ${childLine.number} 行：嵌套映射里不是 "键: 值" 形式`));
        if (childKeys.has(pair.entry.key)) return failure(t(`第 ${childLine.number} 行：重复的键 "${pair.entry.key}"`));
        childKeys.add(pair.entry.key);
        if (pair.entry.value === undefined) {
          const deeper = skipTrivia(index + 1);
          if (deeper < lines.length && (lines[deeper]?.indent ?? 0) > childIndent) {
            return failure(t(`第 ${childLine.number} 行：只支持一层嵌套`));
          }
          entries.push({ key: pair.entry.key, value: '' });
        } else {
          const scalar = parseScalar(pair.entry.value, childLine.number);
          if (!scalar.ok) return scalar;
          entries.push({ key: pair.entry.key, value: scalar.value });
        }
        index += 1;
      }
      fields.push({ key: entry.key, value: { kind: 'map', entries } });
      cursor = index;
      continue;
    }

    if (entry.value === undefined) {
      fields.push({ key: entry.key, value: { kind: 'scalar', value: '' } });
      cursor += 1;
      continue;
    }
    const scalar = parseScalar(entry.value, line.number);
    if (!scalar.ok) return scalar;
    if (scalar.items !== undefined) {
      fields.push({ key: entry.key, value: { kind: 'list', items: scalar.items } });
    } else {
      fields.push({ key: entry.key, value: { kind: 'scalar', value: scalar.value } });
    }
    cursor += 1;
  }
  return { ok: true, fields };
}