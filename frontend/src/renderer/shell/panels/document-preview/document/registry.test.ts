import { describe, expect, it } from 'vitest';
import type { DocumentPreviewDefinition } from './contract';
import { DocumentPreviewRegistry, matchingDocumentPreviews, resolveDocumentPreview } from './registry';
import { documentFileName, matchedSuffixLength, normalizeSuffix, suffixOf } from './suffix';
import { registerBuiltinDocumentPreviews } from '../builtins';
import { NO_VIEWER_REASON, UNVIEWABLE_BINARY_REASON } from './unviewable';
import { documentPreviewRoutingTable } from './routing';

const render = () => null;

function definition(partial: Partial<DocumentPreviewDefinition> & Pick<DocumentPreviewDefinition, 'id' | 'extensions'>): DocumentPreviewDefinition {
  return {
    priority: 'builtin',
    title: () => partial.id,
    loading: 'text',
    renderer: render,
    ...partial,
  };
}

describe('suffix matching', () => {
  it('normalizes declared suffixes and paths', () => {
    expect(normalizeSuffix('.TAR.GZ')).toBe('tar.gz');
    expect(documentFileName('C:\\Work\\Notes.MD')).toBe('notes.md');
    expect(documentFileName('/a/b/file.tar.gz')).toBe('file.tar.gz');
    expect(suffixOf('C:\\Work\\App.TSX')).toBe('tsx');
    expect(matchedSuffixLength('notes.md', ['MD'])).toBe(2);
  });

  it('matches exact suffixes only, never substrings', () => {
    expect(matchedSuffixLength('notes.md', ['md'])).toBe(2);
    expect(matchedSuffixLength('notes.md.bak', ['md'])).toBe(0);
    expect(matchedSuffixLength('cmdx', ['md'])).toBe(0);
    expect(matchedSuffixLength('bundle.tar.gz', ['tar.gz'])).toBe(6);
  });

  it('lets the longest declared suffix win and keeps registration order as tiebreak', () => {
    const gz = definition({ id: 'gz', extensions: ['gz'] });
    const tarGz = definition({ id: 'tar-gz', extensions: ['tar.gz'] });
    const later = definition({ id: 'later-md', extensions: ['md'] });
    const earlier = definition({ id: 'earlier-md', extensions: ['md'] });
    expect(matchingDocumentPreviews([gz, tarGz], 'bundle.TAR.GZ').map((item) => item.id)).toEqual(['tar-gz', 'gz']);
    expect(matchingDocumentPreviews([earlier, later], 'readme.md').map((item) => item.id)).toEqual(['earlier-md', 'later-md']);
  });

  it('ranks extension implementations above builtin ones', () => {
    const builtin = definition({ id: 'builtin', extensions: ['md'] });
    const extension = definition({ id: 'extension', extensions: ['md'], priority: 'extension' });
    expect(matchingDocumentPreviews([builtin, extension], 'a.md').map((item) => item.id)).toEqual(['extension', 'builtin']);
  });
});

describe('DocumentPreviewRegistry', () => {
  it('registers, resolves, and restores the previous state on dispose', () => {
    const registry = new DocumentPreviewRegistry();
    const md = definition({ id: 'chat', extensions: ['.MD'] });
    const dispose = registry.register(md);
    expect(registry.candidates('notes.md').map((item) => item.id)).toEqual(['chat']);
    expect(registry.get('chat')?.extensions).toEqual(['md']);
    let notified = 0;
    const unsubscribe = registry.subscribe(() => { notified += 1; });
    dispose();
    dispose();
    unsubscribe();
    expect(registry.candidates('notes.md')).toEqual([]);
    expect(notified).toBe(1);
  });

  it('rejects duplicate ids, empty suffixes, stray binary suffixes, and missing reasons', () => {
    const registry = new DocumentPreviewRegistry();
    const dispose = registry.register(definition({ id: 'x', extensions: ['x'] }));
    try {
      expect(() => registry.register(definition({ id: 'x', extensions: ['y'] }))).toThrow('重复');
      expect(() => registry.register(definition({ id: 'empty', extensions: [] }))).toThrow('至少一个');
      expect(() => registry.register(definition({ id: 'stray', extensions: ['a'], binaryExtensions: ['b'] }))).toThrow('不在 extensions');
      expect(() => registry.register(definition({ id: 'lazy', extensions: ['z'], status: 'lazy', reason: '  ' }))).toThrow('必须给出原因');
    } finally {
      dispose();
    }
  });

  it('routes unknown suffixes to the plain-text fallback and known binaries to unviewable', () => {
    const registry = new DocumentPreviewRegistry();
    registry.register(definition({ id: 'plain', extensions: [], fallback: true }));
    const route = registry.resolve('notes.unknown');
    expect(route.kind).toBe('definition');
    if (route.kind === 'definition') {
      expect(route.fallback).toBe(true);
      expect(route.definition.id).toBe('plain');
    }
    expect(registry.resolve('photo.psd')).toEqual({ kind: 'unviewable', reason: UNVIEWABLE_BINARY_REASON });
    expect(registry.resolve('archive.tar.gz')).toEqual({ kind: 'unviewable', reason: UNVIEWABLE_BINARY_REASON });
  });

  it('reports no viewer when a registry has neither match nor fallback', () => {
    const registry = new DocumentPreviewRegistry();
    expect(registry.resolve('notes.txt')).toEqual({ kind: 'unviewable', reason: NO_VIEWER_REASON });
    registry.register(definition({ id: 'explicit', extensions: ['txt'] }));
    expect(resolveDocumentPreview(registry.getSnapshot(), 'notes.txt').kind).toBe('definition');
  });

  it('keeps a fake HTML renderer out: html registration is unviewable', () => {
    const registry = new DocumentPreviewRegistry();
    registerBuiltinDocumentPreviews(registry);
    const route = registry.resolve('page.html');
    expect(route.kind).toBe('definition');
    if (route.kind === 'definition') {
      expect(route.definition.status).toBe('unviewable');
      expect(route.definition.renderer).toBeUndefined();
      expect(route.definition.reason).toContain('不在预览面板中渲染');
    }
  });
});

describe('builtin routing table', () => {
  it('routes representative suffixes to Phase 1 renderers, lazy slots, and unviewable', () => {
    const registry = new DocumentPreviewRegistry();
    const dispose = registerBuiltinDocumentPreviews(registry);
    try {
      const paths = [
        'README.md', 'docs/guide.markdown', 'src/main.ts', 'src/App.TSX', 'package.json',
        'script.py', 'notes.TXT', 'data.csv', 'README', 'notes.md.bak',
        'logo.PNG', 'photo.jpeg', 'web/index.html', 'report.pdf', 'book.xlsx',
        'letter.docx', 'slides.pptx', 'archive.zip', 'bundle.tar.gz', 'design.psd',
      ];
      const table = documentPreviewRoutingTable(paths, registry.getSnapshot());
      // 路由表作为证据打印；断言保证每一类的落点稳定。
      console.info('\npath                 -> id / resolution');
      for (const row of table) {
        console.info(
          `${row.path.padEnd(20)} -> ${row.id ?? '—'}${row.status === undefined ? '' : ` [${row.status}]`}${row.resolution === 'unviewable' ? ' (unviewable)' : row.resolution === 'fallback' ? ' (fallback)' : ''}`,
        );
      }
      const byPath = new Map(table.map((row) => [row.path, row]));
      expect(byPath.get('README.md')?.id).toBe('document-preview/markdown');
      expect(byPath.get('src/main.ts')?.id).toBe('document-preview/code');
      expect(byPath.get('src/App.TSX')?.id).toBe('document-preview/code');
      expect(byPath.get('package.json')?.id).toBe('document-preview/code');
      expect(byPath.get('notes.TXT')?.id).toBe('document-preview/text');
      expect(byPath.get('README')?.resolution).toBe('fallback');
      expect(byPath.get('notes.md.bak')?.resolution).toBe('fallback');
      expect(byPath.get('logo.PNG')?.id).toBe('document-preview/image');
      expect(byPath.get('web/index.html')?.status).toBe('unviewable');
      expect(byPath.get('report.pdf')?.status).toBe('ready');
      expect(byPath.get('report.pdf')?.id).toBe('document-preview/pdf');
      expect(byPath.get('book.xlsx')?.status).toBe('ready');
      expect(byPath.get('book.xlsx')?.id).toBe('document-preview/excel');
      expect(byPath.get('letter.docx')?.status).toBe('ready');
      expect(byPath.get('letter.docx')?.id).toBe('document-preview/office');
      expect(byPath.get('data.csv')?.id).toBe('document-preview/excel');
      expect(byPath.get('archive.zip')?.resolution).toBe('unviewable');
      expect(byPath.get('bundle.tar.gz')?.resolution).toBe('unviewable');
      expect(byPath.get('design.psd')?.resolution).toBe('unviewable');
    } finally {
      dispose();
    }
  });
});