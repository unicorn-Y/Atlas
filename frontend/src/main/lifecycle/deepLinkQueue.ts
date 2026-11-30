import { randomUUID } from 'node:crypto';
import type { AtlasDeepLink, AtlasSettingsSection } from '../../shared/ipc.js';

/**
 * 冷启动深链队列（与 DSH `apps/desktop/src/main.ts` 的 open-url/argv 深链时序对齐）。
 *
 * 问题：深链在 `app.whenReady()` 之前（macOS `open-url`）或窗口 `did-finish-load`
 * 之前（Windows argv）到达时，渲染层还没有订阅者。旧实现把路由塞进一个裸数组，
 * 主窗 ready 的判定、会话窗口所有权、上限淘汰全靠调用方自觉，冷启动第一条深链因此
 * 经常丢。
 *
 * 这里把「解析 → 入队/即时投递 → ready 后消费」收敛为可单测对象：
 * - `receive(raw)` 解析失败返回 false（调用方保持原行为，不吞掉错误 URL）；
 * - 路由型深链（settings / 分享导入）在渲染层订阅后投递，未订阅则排队（上限 32，
 *   丢最旧，和旧实现一致）；
 * - 会话型深链（`atlas://conversation/<id>#/c/<id>/t/<n>`、裸 `#/c/<id>/t/<n>`）
 *   在应用 ready 后交给窗口层直接开/聚焦 —— 轮次信息渲染层 IPC 契约里没有字段，
 *   必须由主进程按窗口所有权处理。
 */

/** 与 electron.ts 既有解析保持一致的设置分区白名单。 */
export const SETTINGS_SECTIONS: ReadonlySet<AtlasSettingsSection> = new Set<AtlasSettingsSection>([
  'atlasIndex', 'models', 'advanced', 'usage', 'limits', 'profiles', 'hooks', 'tools', 'telegram', 'channels',
  'devices', 'localModels', 'shortcuts', 'appearance', 'plugins', 'notifications', 'mcp',
  'skills', 'recipes', 'extensions', 'transfer', 'diagnostics', 'security', 'commands', 'platform',
  'integrations', 'network',
]);

/** 未消费队列上限：冷启动前连点协议链接也不允许无限增长。 */
export const DEEP_LINK_QUEUE_LIMIT = 32;
/** 会话 ID 字符集：与 `openConversationWindow` 的校验一致，保证交接时不会抛错。 */
const CONVERSATION_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
/** 渲染层 `parseDeepLinkHash` 的同一格式：`#/c/<id>` 或 `#/c/<id>/t/<n>`。 */
const HASH_ROUTE_PATTERN = /^#?\/?c\/([^/?#]+)(?:\/t\/(\d{1,7}))?\/?$/i;
const DRAFT_LIMIT = 12_000;

export interface ConversationIntent {
  conversationId: string;
  /** 深链里的对话轮次（`#/c/<id>/t/<n>`）；无轮次时省略。 */
  turnNumber?: number;
}

export type DeepLinkIntent =
  | { kind: 'route'; route: AtlasDeepLink }
  | ({ kind: 'conversation' } & ConversationIntent);

/** 解析 `#/c/<id>/t/<n>`（也接受不带 `#` 的裸形式）；ID 非法或轮次越界返回 null。 */
export function parseConversationHash(raw: string): ConversationIntent | null {
  const match = HASH_ROUTE_PATTERN.exec((raw ?? '').trim());
  if (!match) return null;
  let conversationId = match[1];
  try {
    conversationId = decodeURIComponent(conversationId);
  } catch {
    return null;
  }
  if (!CONVERSATION_ID_PATTERN.test(conversationId)) return null;
  if (match[2] === undefined) return { conversationId };
  const turnNumber = Number(match[2]);
  if (!Number.isInteger(turnNumber) || turnNumber < 1 || turnNumber > 1_000_000) return null;
  return { conversationId, turnNumber };
}

/**
 * 解析 `atlas://` 协议链接。安全校验逐条沿用 electron.ts 的既有规则：
 * 拒绝带凭据/端口/哈希（会话轮次哈希除外）、拒绝多余查询参数、分享链接必须指向
 * 同一 token 的 `/api/shared/<token>`。
 */
export function parseAtlasProtocolLink(raw: string): DeepLinkIntent | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== 'atlas:' || url.username || url.password || url.port) return null;
  let segments: string[];
  try {
    segments = url.pathname.split('/').filter(Boolean).map((segment) => decodeURIComponent(segment));
  } catch {
    return null;
  }

  if (url.hostname === 'share' && segments.length === 1 && /^[A-Za-z0-9_-]{20,128}$/.test(segments[0])) {
    if (url.hash) return null;
    const source = url.searchParams.get('source') ?? '';
    let shared: URL;
    try {
      shared = new URL(source);
    } catch {
      return null;
    }
    if (url.searchParams.size !== 1 || !['http:', 'https:'].includes(shared.protocol) || shared.username || shared.password
        || !shared.pathname.endsWith(`/api/shared/${segments[0]}`)) return null;
    return { kind: 'route', route: { id: randomUUID(), type: 'share-import', token: segments[0], shareUrl: source } };
  }

  if (segments.length !== 1) return null;

  if (url.hostname === 'conversation' && CONVERSATION_ID_PATTERN.test(segments[0])) {
    const allowedParams = [...url.searchParams.keys()];
    if (allowedParams.some((key) => key !== 'draft') || allowedParams.length > 1) return null;
    const draft = url.searchParams.get('draft');
    if (draft !== null && draft.length > DRAFT_LIMIT) return null;
    if (url.hash) {
      // 只有「同会话的轮次哈希」有意义；带草稿时再叠轮次等于两个意图，直接拒绝。
      if (draft !== null) return null;
      const hashIntent = parseConversationHash(url.hash);
      if (!hashIntent || hashIntent.conversationId !== segments[0]) return null;
      return { kind: 'conversation', conversationId: segments[0], ...(hashIntent.turnNumber ? { turnNumber: hashIntent.turnNumber } : {}) };
    }
    return {
      kind: 'route',
      route: { id: randomUUID(), type: 'conversation', conversationId: segments[0], ...(draft !== null ? { draft } : {}) },
    };
  }

  if (!url.search && !url.hash && url.hostname === 'settings' && SETTINGS_SECTIONS.has(segments[0] as AtlasSettingsSection)) {
    return { kind: 'route', route: { id: randomUUID(), type: 'settings', section: segments[0] as AtlasSettingsSection } };
  }
  return null;
}

/** 统一入口：`atlas://` 协议链接优先，其次裸 `#/c/<id>/t/<n>` 哈希路由。 */
export function parseDeepLinkIntent(raw: string): DeepLinkIntent | null {
  const value = (raw ?? '').trim();
  if (!value) return null;
  if (/^atlas:/i.test(value)) return parseAtlasProtocolLink(value);
  const hashIntent = parseConversationHash(value);
  return hashIntent ? { kind: 'conversation', ...hashIntent } : null;
}

/** argv 里像深链的参数（Windows 把协议 URL 作为最后一个 argv 传进来）。 */
export function isDeepLinkArgument(raw: string): boolean {
  return /^atlas:/i.test((raw ?? '').trim()) || parseConversationHash(raw) !== null;
}

/** 在 argv 中找第一条深链参数（冷启动与 second-instance 共用）。 */
export function findDeepLinkArgument(argv: readonly string[]): string | null {
  return argv.find((argument) => isDeepLinkArgument(argument)) ?? null;
}

export interface DeepLinkQueueOptions {
  /** 未消费上限，默认 {@link DEEP_LINK_QUEUE_LIMIT}。 */
  limit?: number;
  /**
   * 会话深链的窗口层出口。应用 ready 后调用，由主进程按窗口所有权开窗/聚焦。
   * 未提供时退化为路由型深链（轮次信息丢失，仅用于无窗口层的测试/嵌入场景）。
   */
  openConversation?: (intent: ConversationIntent) => void;
}

/**
 * 深链队列：应用 ready 前一律排队，ready 后按「路由 → 渲染层订阅者」「会话 → 窗口层」
 * 两条通道消费。所有方法都是同步的，便于在 Electron 事件回调里直接使用。
 */
export class DeepLinkQueue {
  private readonly limit: number;
  private readonly openConversation: ((intent: ConversationIntent) => void) | undefined;
  private pendingRoutes: AtlasDeepLink[] = [];
  private pendingConversations: ConversationIntent[] = [];
  private subscriber: ((route: AtlasDeepLink) => void) | null = null;
  private ready = false;

  constructor(options: DeepLinkQueueOptions = {}) {
    this.limit = Math.max(1, options.limit ?? DEEP_LINK_QUEUE_LIMIT);
    this.openConversation = options.openConversation;
  }

  /** 收到一条原始深链；解析失败返回 false，调用方据此决定是否提示/忽略。 */
  receive(raw: string): boolean {
    const intent = parseDeepLinkIntent(raw);
    if (!intent) return false;
    if (intent.kind === 'conversation') {
      if (!this.ready) {
        this.pendingConversations.push(this.conversationOf(intent));
        this.trim(this.pendingConversations);
        return true;
      }
      this.deliverConversation(this.conversationOf(intent));
      return true;
    }
    if (this.subscriber && this.ready) {
      this.subscriber(intent.route);
      return true;
    }
    this.pendingRoutes.push(intent.route);
    this.trim(this.pendingRoutes);
    return true;
  }

  /** 主窗（或应用）已 ready：补发 ready 前到达的会话深链与已排队路由。 */
  markReady(): void {
    if (this.ready) return;
    this.ready = true;
    for (const intent of this.pendingConversations.splice(0)) this.deliverConversation(intent);
    this.flushRoutes();
  }

  /**
   * 渲染层订阅深链。返回尚未投递的路由（由调用方按既有 IPC 契约返回给渲染层），
   * 之后的深链通过 `deliver` 实时推送。
   */
  attach(deliver: (route: AtlasDeepLink) => void): AtlasDeepLink[] {
    this.subscriber = deliver;
    return this.ready ? this.drainRoutes() : [];
  }

  /** 渲染层离开（did-start-loading / 退订）：后续路由重新排队，等下一次订阅。 */
  detach(): void {
    this.subscriber = null;
  }

  /** 当前排队量（路由 + 会话），便于诊断日志与测试。 */
  get size(): number {
    return this.pendingRoutes.length + this.pendingConversations.length;
  }

  /** 已排队但尚未投递的路由（不消费）。 */
  pendingRouteList(): AtlasDeepLink[] {
    return [...this.pendingRoutes];
  }

  clear(): void {
    this.pendingRoutes = [];
    this.pendingConversations = [];
  }

  private conversationOf(intent: Extract<DeepLinkIntent, { kind: 'conversation' }>): ConversationIntent {
    return {
      conversationId: intent.conversationId,
      ...(intent.turnNumber !== undefined ? { turnNumber: intent.turnNumber } : {}),
    };
  }

  private deliverConversation(intent: ConversationIntent): void {
    if (this.openConversation) {
      this.openConversation(intent);
      return;
    }
    // 没有窗口层出口时退化成渲染层路由：至少不让深链静默丢失（轮次无法表达）。
    this.pushRoute({ id: randomUUID(), type: 'conversation', conversationId: intent.conversationId });
  }

  private flushRoutes(): void {
    if (!this.subscriber) return;
    for (const route of this.drainRoutes()) this.subscriber(route);
  }

  private drainRoutes(): AtlasDeepLink[] {
    const routes = this.pendingRoutes;
    this.pendingRoutes = [];
    return routes;
  }

  private pushRoute(route: AtlasDeepLink): void {
    if (this.subscriber && this.ready) {
      this.subscriber(route);
      return;
    }
    this.pendingRoutes.push(route);
    this.trim(this.pendingRoutes);
  }

  private trim<T>(queue: T[]): void {
    if (queue.length > this.limit) queue.splice(0, queue.length - this.limit);
  }
}