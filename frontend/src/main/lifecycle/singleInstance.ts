import { findDeepLinkArgument, parseDeepLinkIntent } from './deepLinkQueue.js';

/**
 * 单实例所有权与第二实例路由。
 *
 * 复用 DSH `apps/desktop/src/desktop/single-instance.ts` 的契约（`claimDesktopSingleInstance`：
 * 抢锁失败即 quit，成功后把后续启动交给 owner），并补上 Atlas 需要的两件事：
 * 1. **argv 深链解析**：Windows 把 `atlas://...` 作为第二实例的最后一条 argv 传入，
 *    owner 必须把它交回深链队列，而不是只把主窗提到前面。
 * 2. **按窗口所有权聚焦**：深链指向的会话窗口已经存在就聚焦那个窗口；否则交给窗口层
 *    开新窗，绝不把用户的对话窗口顶到主窗后面。
 */

export type SecondInstanceListener = (
  event: unknown,
  argv: string[],
  workingDirectory: string,
  additionalData?: unknown,
) => void;

export type OpenUrlListener = (event: { preventDefault(): void }, url: string) => void;

/** claim 所需的最小 Electron application 表面（便于用假 app 单测）。 */
export interface SingleInstanceApplication {
  requestSingleInstanceLock(): boolean;
  quit(): void;
  on(event: 'second-instance', listener: SecondInstanceListener): unknown;
  on(event: 'open-url', listener: OpenUrlListener): unknown;
}

export interface SingleInstanceRouting {
  /** 把原始深链交给 DeepLinkQueue；返回 false 表示无法解析。 */
  receiveDeepLink(url: string): boolean;
  /** 聚焦/重建主窗。 */
  focusMainWindow(): void;
  /** 聚焦已经拥有该会话的窗口；没有该窗口返回 false。 */
  focusConversationWindow?(conversationId: string): boolean;
}

export interface SecondInstancePlan {
  /** 第二实例命令行里的深链；没有则为 null。 */
  url: string | null;
  /** 开机自启/托盘后台启动（`--background`），不应抢占焦点。 */
  backgroundLaunch: boolean;
  focus: 'main' | 'conversation' | 'none';
  /** `focus === 'conversation'` 时目标窗口拥有的会话。 */
  conversationId?: string;
}

/** A live ownership lookup or a snapshot; electron.ts passes the registry getter. */
export type KnownConversations = ReadonlySet<string> | (() => ReadonlySet<string>);

function resolveKnownConversations(known: KnownConversations | undefined): ReadonlySet<string> | undefined {
  return typeof known === 'function' ? known() : known;
}

/**
 * 纯路由决策：深链指向的会话窗口已存在 → 聚焦该窗口；否则聚焦/重建主窗。
 * 纯后台启动（没有深链）不抢焦点 —— 开机自启不该把用户从正在用的窗口里拽走。
 */
export function planSecondInstance(
  argv: readonly string[],
  options: { knownConversations?: KnownConversations } = {},
): SecondInstancePlan {
  const url = findDeepLinkArgument(argv);
  const backgroundLaunch = argv.includes('--background');
  if (!url) return { url: null, backgroundLaunch, focus: backgroundLaunch ? 'none' : 'main' };

  const intent = parseDeepLinkIntent(url);
  // 会话目标有两种形态：轮次哈希（窗口层意图）与 `atlas://conversation/<id>`（渲染层路由）。
  // 两者都指向同一会话窗口，所有权路由必须都识别。
  const conversationId = intent?.kind === 'conversation'
    ? intent.conversationId
    : intent?.kind === 'route' && intent.route.type === 'conversation'
      ? intent.route.conversationId
      : undefined;
  const knownConversations = resolveKnownConversations(options.knownConversations);
  if (conversationId && knownConversations?.has(conversationId)) {
    return { url, backgroundLaunch, focus: 'conversation', conversationId };
  }
  // 显式深链是用户动作，即便进程是带 --background 起来的也要把目标窗口带到前面。
  return { url, backgroundLaunch, focus: 'main' };
}

/** 执行一次第二实例路由（导出以便单测直接驱动，不必伪造 Electron 事件）。 */
export function applySecondInstance(plan: SecondInstancePlan, routing: SingleInstanceRouting): void {
  const received = plan.url ? routing.receiveDeepLink(plan.url) : false;
  if (plan.focus === 'conversation' && plan.conversationId) {
    const focusedOwner = routing.focusConversationWindow?.(plan.conversationId) ?? false;
    // 已有窗口就聚焦它；否则深链队列已经负责开窗，没有再聚焦主窗的理由。
    if (!focusedOwner && !received) routing.focusMainWindow();
    return;
  }
  if (plan.focus === 'main') routing.focusMainWindow();
}

/**
 * 抢单实例锁并注册 second-instance / open-url。抢锁失败即退出并返回 false
 * （与 DSH 一致：第二个进程不允许触碰 Desktop profile）。
 */
export function claimSingleInstance(
  application: SingleInstanceApplication,
  routing: SingleInstanceRouting,
  options: { knownConversations?: KnownConversations } = {},
): boolean {
  if (!application.requestSingleInstanceLock()) {
    application.quit();
    return false;
  }
  application.on('second-instance', (_event, argv) => {
    applySecondInstance(planSecondInstance(argv, options), routing);
  });
  application.on('open-url', (event, url) => {
    event.preventDefault();
    routing.receiveDeepLink(url);
  });
  return true;
}