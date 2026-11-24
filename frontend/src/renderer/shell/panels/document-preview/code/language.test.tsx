import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { CodeBody } from './CodeBody';
import { codePreviewDefinition } from './index';
import { CODE_EXTENSIONS, fenceFor, fencedCode, languageForPath } from './language';

describe('language inference', () => {
  it('maps representative suffixes case-insensitively', () => {
    expect(languageForPath('src/main.ts')).toBe('typescript');
    expect(languageForPath('src/App.TSX')).toBe('typescript');
    expect(languageForPath('script.py')).toBe('python');
    expect(languageForPath('main.go')).toBe('go');
    expect(languageForPath('lib.rs')).toBe('rust');
    expect(languageForPath('config.yml')).toBe('yaml');
    expect(languageForPath('Cargo.toml')).toBe('ini');
    expect(languageForPath('Dockerfile')).toBeUndefined();
    expect(languageForPath('data.unknownext')).toBeUndefined();
    expect(CODE_EXTENSIONS).toContain('ts');
  });
});

describe('fenced code generation', () => {
  it('builds a fence longer than any backtick run in the code', () => {
    expect(fenceFor('plain')).toBe('```');
    expect(fenceFor('a ``` b')).toBe('````');
    expect(fenceFor('a ````` b')).toBe('``````');
    expect(fencedCode('const x = 1;', 'typescript')).toBe('```typescript\nconst x = 1;\n```');
  });
});

describe('CodeBody smoke rendering', () => {
  it('highlights known languages', () => {
    const html = renderToStaticMarkup(<CodeBody path="main.ts" definition={codePreviewDefinition()}
      content={{ kind: 'text', text: 'const answer: number = 42;' }} />);
    expect(html).toContain('data-code-preview');
    expect(html).toContain('hljs');
    expect(html).toContain('language-typescript');
    expect(html).toContain('answer');
  });

  it('falls back to a plain pre for unknown suffixes and keeps backticks intact', () => {
    const html = renderToStaticMarkup(<CodeBody path="notes.zzz" definition={codePreviewDefinition()}
      content={{ kind: 'text', text: 'literal ``` fence' }} />);
    expect(html).toContain('data-code-preview');
    expect(html).not.toContain('hljs');
    expect(html).toContain('literal ``` fence');
  });

  it('reports binary content as unviewable', () => {
    const html = renderToStaticMarkup(<CodeBody path="main.ts" definition={codePreviewDefinition()}
      content={{ kind: 'bytes', data: new Uint8Array([0, 1, 2]) }} />);
    expect(html).toContain('data-document-unviewable');
  });
});