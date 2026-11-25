import path from 'node:path';
import { pathToFileURL } from 'node:url';

/**
 * Renderer 入口解析与「旁聊」窗口 URL 组装。
 *
 * 打包版旁聊窗口曾经 100% 白屏：窗口 load 的是硬编码的 `../renderer/index.html`，
 * 这个路径只在旧开发布局里存在。编译后的主进程在 `dist-electron/main/`，Vite 的
 * 渲染层产物在 `dist/index.html`（electron-builder `files` 会把 `dist/**` 一起塞进
 * `app.asar`，所以打包后真实路径是 `<resources>/app.asar/dist/index.html`）。
 * 这里把入口解析收敛成可单测的纯函数：注入 `exists` 即可模拟打包/开发两种目录结构，
 * 并统一用 `pathToFileURL` 生成 `file:` URL（Windows 盘符、空格、中文路径都不会再拼错）。
 */

/** 主进程编译产物目录 → 渲染层产物：`dist-electron/main` 上跳两级到应用根。 */
export const RENDERER_ENTRY_RELATIVE = '../../dist/index.html';
/** 兼容旧构建布局；仅当新入口不存在时才回退。 */
export const LEGACY_RENDERER_ENTRY_RELATIVE = '../../renderer/index.html';
/** 旁聊问题最长 12000 字符，与 electron.ts 的既有上限一致。 */
export const SIDE_CHAT_QUESTION_LIMIT = 12_000;

const CONVERSATION_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

export interface RendererEntryOptions {
  /** 编译后主进程入口所在目录（electron.ts 里的 `here`）。 */
  mainDir: string;
  /** 渲染层产物目录名，默认 `dist`；测试可换成任意布局。 */
  rendererDir?: string;
  /** 文件存在性探测；默认由调用方注入 `fs.existsSync`，本模块自身不触碰磁盘。 */
  exists: (candidate: string) => boolean;
}

export interface ResolvedRendererEntry {
  /** 实际要 load 的入口；所有候选都不存在时是首选候选（由调用方决定如何报错）。 */
  entry: string;
  /** 按优先级排列的候选，便于日志说明"为什么选它"。 */
  candidates: string[];
  /** 至少一个候选真实存在。 */
  resolved: boolean;
}

/**
 * 按优先级列出渲染层入口候选：`dist/index.html`（Vite 正式产物）→`renderer/index.html`
 * （旧布局）。顺序即语义：越靠前越权威，回退只为兼容历史构建。
 */
export function rendererEntryCandidates(mainDir: string, rendererDir = 'dist'): string[] {
  return [
    path.resolve(mainDir, '../../', rendererDir, 'index.html'),
    path.resolve(mainDir, LEGACY_RENDERER_ENTRY_RELATIVE),
  ];
}

/** 解析打包/开发环境里真实存在的 renderer 入口。 */
export function resolveRendererEntry(options: RendererEntryOptions): ResolvedRendererEntry {
  const candidates = rendererEntryCandidates(options.mainDir, options.rendererDir);
  for (const candidate of candidates) {
    if (options.exists(candidate)) return { entry: candidate, candidates, resolved: true };
  }
  return { entry: candidates[0], candidates, resolved: false };
}

export interface SideChatTarget {
  conversationId: string;
  initialQuestion?: string;
}

/** 旁聊页的查询串：先校验 ID，再截断问题，避免把超长内容塞进 URL。 */
export function sideChatQuery(target: SideChatTarget): string {
  if (!CONVERSATION_ID_PATTERN.test(target.conversationId)) throw new Error('无效的会话 ID。');
  const params = new URLSearchParams({ sideChat: '1', conversationId: target.conversationId });
  const question = target.initialQuestion?.slice(0, SIDE_CHAT_QUESTION_LIMIT);
  if (question) params.set('question', question);
  return params.toString();
}

/** 把 `file:` 入口拼成带查询/哈希的 URL（用 URL API 编码，不手工拼 `?`）。 */
export function rendererFileUrl(entry: string, query?: string, hash?: string): string {
  const url = new URL(pathToFileURL(entry).href);
  if (query) url.search = query.startsWith('?') ? query.slice(1) : query;
  if (hash) url.hash = hash.startsWith('#') ? hash.slice(1) : hash;
  return url.href;
}

export interface SideChatLoadTargetOptions extends SideChatTarget {
  /** 编译后主进程入口目录（electron.ts 的 `here`）。 */
  mainDir: string;
  /** 开发服务器地址；存在时走 http，生产走 file。 */
  devServerUrl?: string;
  /** 显式指定入口（调用方已解析过时复用，避免重复探测）。 */
  entry?: string;
  /** 入口探测注入；仅在没有显式 `entry` 时使用。 */
  exists?: (candidate: string) => boolean;
  rendererDir?: string;
}

export interface SideChatLoadTarget {
  kind: 'dev' | 'file';
  url: string;
  /** `kind === 'file'` 时的入口绝对路径。 */
  entry?: string;
  /** 生产环境入口是否存在（开发环境恒为 true）。 */
  entryResolved: boolean;
}

/**
 * 旁聊窗口真正要 load 的目标。开发环境走 Vite（`/?sideChat=1...`），打包环境走
 * `pathToFileURL(真实入口)` —— 这一步替换掉了历史上写死的 `../renderer/index.html`。
 */
export function buildSideChatLoadTarget(options: SideChatLoadTargetOptions): SideChatLoadTarget {
  const query = sideChatQuery(options);
  const devUrl = options.devServerUrl?.replace(/\/$/, '');
  if (devUrl) return { kind: 'dev', url: `${devUrl}/?${query}`, entryResolved: true };

  const resolved = options.entry
    ? { entry: path.resolve(options.entry), candidates: [path.resolve(options.entry)], resolved: true }
    : resolveRendererEntry({
      mainDir: options.mainDir,
      ...(options.rendererDir ? { rendererDir: options.rendererDir } : {}),
      exists: options.exists ?? (() => true),
    });
  return {
    kind: 'file',
    url: rendererFileUrl(resolved.entry, query),
    entry: resolved.entry,
    entryResolved: resolved.resolved,
  };
}

/** 判断一个 URL 是否就是当前构建的 renderer 入口（导航守卫复用同一份解析）。 */
export function isRendererEntryUrl(raw: string, entry: string): boolean {
  try {
    const target = new URL(raw);
    const expected = new URL(pathToFileURL(entry).href);
    return target.protocol === 'file:' && expected.protocol === 'file:'
      && decodeURIComponent(target.pathname) === decodeURIComponent(expected.pathname);
  } catch {
    return false;
  }
}