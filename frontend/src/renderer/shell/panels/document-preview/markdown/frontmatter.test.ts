import { describe, expect, it } from 'vitest';
import { parseFrontmatter, splitFrontmatter } from './frontmatter';

describe('splitFrontmatter', () => {
  it('splits a leading block and leaves the Markdown body', () => {
    const split = splitFrontmatter('---\ntitle: Hello\ntags: [a, b]\n---\n# Body\n');
    expect(split?.source).toBe('title: Hello\ntags: [a, b]');
    expect(split?.body).toBe('# Body\n');
  });

  it('accepts CRLF, a BOM, an empty block, and the ... terminator', () => {
    expect(splitFrontmatter('\uFEFF---\r\ntitle: x\r\n---\r\nbody')?.body).toBe('body');
    expect(splitFrontmatter('---\n---\nbody')).toEqual({ source: '', body: 'body' });
    expect(splitFrontmatter('---\na: b\n...\nbody')).toEqual({ source: 'a: b', body: 'body' });
  });

  it('requires the opening fence on the first line and a closing fence', () => {
    expect(splitFrontmatter('\ntitle: x\n---\nbody')).toBeUndefined();
    expect(splitFrontmatter('---\ntitle: x')).toBeUndefined();
    expect(splitFrontmatter('text only')).toBeUndefined();
  });
});

describe('parseFrontmatter — valid subset', () => {
  it('parses scalars, quoted strings, and inline comments', () => {
    const parsed = parseFrontmatter([
      'title: Hello world',
      'quoted: "a # b"',
      "single: 'it''s fine'",
      'url: https://example.com/path#frag',
      'count: 0012',
      'enabled: true',
      'empty:',
      'comment: value # trailing',
    ].join('\n'));
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    const fields = new Map(parsed.fields.map((field) => [field.key, field.value]));
    expect(fields.get('title')).toEqual({ kind: 'scalar', value: 'Hello world' });
    expect(fields.get('quoted')).toEqual({ kind: 'scalar', value: 'a # b' });
    expect(fields.get('single')).toEqual({ kind: 'scalar', value: "it's fine" });
    expect(fields.get('url')).toEqual({ kind: 'scalar', value: 'https://example.com/path#frag' });
    expect(fields.get('count')).toEqual({ kind: 'scalar', value: '0012' });
    expect(fields.get('enabled')).toEqual({ kind: 'scalar', value: 'true' });
    expect(fields.get('empty')).toEqual({ kind: 'scalar', value: '' });
    expect(fields.get('comment')).toEqual({ kind: 'scalar', value: 'value' });
  });

  it('parses inline arrays with quoted commas and empty arrays', () => {
    const parsed = parseFrontmatter('tags: [one, "two, three", \'four\']\nnone: []');
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.fields[0]?.value).toEqual({ kind: 'list', items: ['one', 'two, three', 'four'] });
    expect(parsed.fields[1]?.value).toEqual({ kind: 'list', items: [] });
  });

  it('parses block arrays', () => {
    const parsed = parseFrontmatter('tags:\n  - alpha\n  - "beta gamma"\nnext: yes');
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.fields[0]?.value).toEqual({ kind: 'list', items: ['alpha', 'beta gamma'] });
    expect(parsed.fields[1]?.value).toEqual({ kind: 'scalar', value: 'yes' });
  });

  it('parses one level of nested mapping', () => {
    const parsed = parseFrontmatter('author:\n  name: Ada\n  email: ada@example.com\nversion: 2');
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.fields[0]?.value).toEqual({
      kind: 'map',
      entries: [{ key: 'name', value: 'Ada' }, { key: 'email', value: 'ada@example.com' }],
    });
    expect(parsed.fields[1]?.value).toEqual({ kind: 'scalar', value: '2' });
  });

  it('accepts CRLF, a BOM, blank lines, and comment-only lines', () => {
    const parsed = parseFrontmatter('\uFEFF# header\r\n\r\nname: Ada\r\n\r\n# tail\r\nrole: writer\r\n');
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.fields.map((field) => field.key)).toEqual(['name', 'role']);
  });

  it('returns no fields for empty or comment-only sources', () => {
    expect(parseFrontmatter('')).toEqual({ ok: true, fields: [] });
    expect(parseFrontmatter('# only a comment\n')).toEqual({ ok: true, fields: [] });
  });
});

describe('parseFrontmatter — invalid and edge cases', () => {
  it('rejects tabs in indentation with a line number', () => {
    const parsed = parseFrontmatter('a:\n\tb: c');
    expect(parsed.ok).toBe(false);
    if (parsed.ok) return;
    expect(parsed.reason).toContain('第 2 行');
    expect(parsed.reason).toContain('制表符');
  });

  it('rejects top-level lists and unkeyed lines', () => {
    expect(parseFrontmatter('- one\n- two').ok).toBe(false);
    expect(parseFrontmatter('just text').ok).toBe(false);
  });

  it('rejects unclosed or malformed quoted scalars', () => {
    expect(parseFrontmatter('name: "Ada').ok).toBe(false);
    expect(parseFrontmatter("name: 'Ada").ok).toBe(false);
    expect(parseFrontmatter('name: "Ada" extra').ok).toBe(false);
  });

  it('rejects unclosed arrays and empty inline items', () => {
    expect(parseFrontmatter('tags: [a, b').ok).toBe(false);
    expect(parseFrontmatter('tags: [a, , b]').ok).toBe(false);
  });

  it('rejects duplicate keys at both levels', () => {
    expect(parseFrontmatter('a: 1\na: 2').ok).toBe(false);
    expect(parseFrontmatter('author:\n  name: a\n  name: b').ok).toBe(false);
  });

  it('rejects nesting deeper than one level', () => {
    const parsed = parseFrontmatter('author:\n  contact:\n    email: a@b.c');
    expect(parsed.ok).toBe(false);
    if (parsed.ok) return;
    expect(parsed.reason).toContain('只支持一层嵌套');
  });

  it('keeps empty strings distinct from missing values', () => {
    const parsed = parseFrontmatter('quoted: ""\nmissing:');
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.fields).toEqual([
      { key: 'quoted', value: { kind: 'scalar', value: '' } },
      { key: 'missing', value: { kind: 'scalar', value: '' } },
    ]);
  });
});