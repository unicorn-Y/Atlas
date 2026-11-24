import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import {
  SIDE_CHAT_QUESTION_LIMIT,
  buildSideChatLoadTarget,
  isRendererEntryUrl,
  rendererEntryCandidates,
  rendererFileUrl,
  resolveRendererEntry,
  sideChatQuery,
} from './sideChatUrl.js';

/** 打包后的典型布局：<app>/dist-electron/main/electron.js + <app>/dist/index.html。 */
const APP_ROOT = path.resolve('/atlas-app');
const MAIN_DIR = path.join(APP_ROOT, 'dist-electron', 'main');
const DIST_ENTRY = path.join(APP_ROOT, 'dist', 'index.html');
const LEGACY_ENTRY = path.join(APP_ROOT, 'renderer', 'index.html');

describe('renderer entry resolution', () => {
  it('resolves the packaged dist entry from the compiled main directory', () => {
    expect(rendererEntryCandidates(MAIN_DIR)[0]).toBe(DIST_ENTRY);
    const resolved = resolveRendererEntry({ mainDir: MAIN_DIR, exists: (candidate) => candidate === DIST_ENTRY });
    expect(resolved).toMatchObject({ entry: DIST_ENTRY, resolved: true });
  });

  it('falls back to the legacy renderer layout only when dist is missing', () => {
    const resolved = resolveRendererEntry({ mainDir: MAIN_DIR, exists: (candidate) => candidate === LEGACY_ENTRY });
    expect(resolved).toMatchObject({ entry: LEGACY_ENTRY, resolved: true });
  });

  it('reports the primary candidate (never a made-up path) when no entry exists yet', () => {
    const resolved = resolveRendererEntry({ mainDir: MAIN_DIR, exists: () => false });
    expect(resolved.resolved).toBe(false);
    expect(resolved.entry).toBe(DIST_ENTRY);
    expect(resolved.candidates[0]).toBe(DIST_ENTRY);
  });
});

describe('side chat URL (packaged white-screen regression)', () => {
  it('loads the real dist entry through pathToFileURL, not ../renderer/index.html', () => {
    const target = buildSideChatLoadTarget({
      mainDir: MAIN_DIR,
      conversationId: 'conv_1',
      exists: (candidate) => candidate === DIST_ENTRY,
    });
    expect(target.kind).toBe('file');
    expect(target.entry).toBe(DIST_ENTRY);
    expect(target.entryResolved).toBe(true);
    expect(target.url.startsWith('file:')).toBe(true);
    // Windows 盘符、空格与中文目录都必须被 pathToFileURL 正确转义并可无损还原。
    expect(path.normalize(fileURLToPath(target.url))).toBe(path.normalize(DIST_ENTRY));
    expect(target.url).not.toContain('renderer/index.html');
  });

  it('keeps sideChat/conversationId/question in the query and encodes reserved characters', () => {
    const target = buildSideChatLoadTarget({
      mainDir: MAIN_DIR,
      conversationId: 'conv_2',
      initialQuestion: '为什么 # 和 & 会破坏 URL？',
      entry: DIST_ENTRY,
    });
    const url = new URL(target.url);
    expect(url.searchParams.get('sideChat')).toBe('1');
    expect(url.searchParams.get('conversationId')).toBe('conv_2');
    expect(url.searchParams.get('question')).toBe('为什么 # 和 & 会破坏 URL？');
    expect(url.hash).toBe('');
  });

  it('uses the Vite dev server in development', () => {
    const target = buildSideChatLoadTarget({
      mainDir: MAIN_DIR,
      conversationId: 'conv_3',
      devServerUrl: 'http://127.0.0.1:5173/',
      exists: () => false,
    });
    expect(target).toMatchObject({ kind: 'dev', entryResolved: true });
    expect(target.url).toBe('http://127.0.0.1:5173/?sideChat=1&conversationId=conv_3');
  });

  it('rejects ids the window layer would refuse anyway', () => {
    expect(() => sideChatQuery({ conversationId: '../etc/passwd' })).toThrow('无效的会话 ID。');
    expect(() => sideChatQuery({ conversationId: '' })).toThrow('无效的会话 ID。');
  });

  it('caps the initial question instead of putting unbounded text in a URL', () => {
    const query = sideChatQuery({ conversationId: 'conv_4', initialQuestion: 'x'.repeat(20_000) });
    const params = new URLSearchParams(query);
    expect(params.get('question')).toHaveLength(SIDE_CHAT_QUESTION_LIMIT);
  });

  it('builds file URLs with query and hash without hand-concatenating separators', () => {
    const url = new URL(rendererFileUrl(DIST_ENTRY, 'a=1&b=2', '#/c/conv_5/t/3'));
    expect(url.searchParams.get('a')).toBe('1');
    expect(url.hash).toBe('#/c/conv_5/t/3');
  });

  it('recognises the entry URL regardless of query/hash but not other pages', () => {
    const entryUrl = rendererFileUrl(DIST_ENTRY, 'sideChat=1');
    expect(isRendererEntryUrl(entryUrl, DIST_ENTRY)).toBe(true);
    expect(isRendererEntryUrl(rendererFileUrl(DIST_ENTRY, 'x=1', '#/c/a/t/2'), DIST_ENTRY)).toBe(true);
    expect(isRendererEntryUrl(rendererFileUrl(path.join(APP_ROOT, 'dist', 'task-hud.html')), DIST_ENTRY)).toBe(false);
    expect(isRendererEntryUrl('https://example.com/', DIST_ENTRY)).toBe(false);
  });
});