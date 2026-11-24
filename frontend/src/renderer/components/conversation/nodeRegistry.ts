import type {
  ConversationNodeDefinition,
} from '../ConversationActivity';
import { registerConversationNode as registerLegacyConversationNode } from '../ConversationActivity';
import type { TimelineItem } from '../timeline';

export type { ConversationNodeDefinition, ConversationNodeProps } from '../ConversationActivity';

/**
 * 内置时间线节点的 kind。它们由 ConversationActivity 的权威渲染表提供，扩展注册永不覆写。
 * DSH ui-conversation 的 Definition 注册表同样是「key 唯一 + 注册即抛重复」语义。
 */
export const BUILTIN_CONVERSATION_NODE_KINDS = [
  'user', 'reply', 'reasoning', 'steps', 'approval', 'question', 'plan', 'trust',
  'foreground', 'handoff', 'group', 'checks', 'cancelled', 'notice', 'lsp', 'review',
  'component', 'artifact', 'done', 'failed',
] as const;

export type BuiltinConversationNodeKind = (typeof BUILTIN_CONVERSATION_NODE_KINDS)[number];

const BUILTIN_KINDS: ReadonlySet<string> = new Set(BUILTIN_CONVERSATION_NODE_KINDS);

export function isBuiltinConversationNodeKind(kind: string): kind is BuiltinConversationNodeKind {
  return BUILTIN_KINDS.has(kind);
}

export interface RegisterConversationNodeOptions {
  /**
   * 覆写已注册的扩展节点（内置 kind 永远不可覆写，仍抛 already registered）。
   * 覆写注册的 disposer 只撤销这一次覆写，并把被覆写的上一份定义装回去。
   */
  override?: boolean;
}

/** 一个 item 的渲染归属：内置节点走既有 TimelineRow，扩展节点走注册的 renderer。 */
export type ConversationNodeBinding =
  | { source: 'builtin'; kind: BuiltinConversationNodeKind }
  | { source: 'extension'; kind: string; definition: ConversationNodeDefinition };

interface ExtensionEntry {
  definition: ConversationNodeDefinition;
  /** 既有权威表的注销函数；单独保存，覆写时需要在不标记 ownerDisposed 的情况下换掉它。 */
  disposeLegacy: () => void;
  /** 定义的所有者已经调用过自己的 disposer；被覆写期间也不会再被装回去。 */
  ownerDisposed?: boolean;
}

const extensions = new Map<string, ExtensionEntry>();
const listeners = new Set<() => void>();
let revision = 0;

function notify(): void {
  revision += 1;
  for (const listener of listeners) listener();
}

/** 订阅注册表变化（扩展渲染器晚注册/卸载时让已挂载的切片重新解析 kind）。 */
export function subscribeConversationNodes(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** 注册表版本号；与 {@link subscribeConversationNodes} 配对供 useSyncExternalStore 使用。 */
export function conversationNodeRevision(): number {
  return revision;
}

export function listRegisteredConversationNodeKinds(): string[] {
  return [...BUILTIN_CONVERSATION_NODE_KINDS, ...extensions.keys()];
}

/**
 * 按 node kind 注册一个 Keyed 渲染器，返回只撤销这次注册的 disposer。
 *
 * 唯一性语义与 ConversationActivity.registerConversationNode 完全对齐：
 * - 内置 kind 已由权威表占用 → 抛 `Conversation node renderer already registered: <kind>`；
 * - 同名扩展已存在且未声明 override → 同样抛错；
 * - 定义带 match 时，事件认领仍交给既有 timeline 的 registerExtensionNodeClaim，
 *   因此 ConversationActivity / MessageThread 与新的 Keyed 渲染器看到同一份认领表。
 */
export function registerConversationNode(
  definition: ConversationNodeDefinition,
  options: RegisterConversationNodeOptions = {},
): () => void {
  const kind = definition.kind.trim();
  if (!kind) throw new Error('Conversation node kind is required');
  if (isBuiltinConversationNodeKind(kind)) {
    throw new Error(`Conversation node renderer already registered: ${kind}`);
  }
  const previous = extensions.get(kind);
  if (previous && !options.override) {
    throw new Error(`Conversation node renderer already registered: ${kind}`);
  }
  // 覆写：先注销旧渲染器（同时清掉它的 event claim），再以同一份权威表注册新定义。
  previous?.disposeLegacy();
  const normalized: ConversationNodeDefinition = { ...definition, kind };
  let disposeLegacy: () => void;
  try {
    disposeLegacy = registerLegacyConversationNode(normalized);
  } catch (error) {
    if (previous) {
      // 注册失败时把旧定义装回去，注册表不能停在「有一项但已失效」的状态。
      previous.disposeLegacy = registerLegacyConversationNode(previous.definition);
      extensions.set(kind, previous);
      notify();
    }
    throw error;
  }
  const entry: ExtensionEntry = { definition: normalized, disposeLegacy };
  extensions.set(kind, entry);
  notify();
  return () => {
    entry.ownerDisposed = true;
    if (extensions.get(kind) !== entry) return;
    extensions.delete(kind);
    entry.disposeLegacy();
    if (previous && !previous.ownerDisposed) {
      // 恢复被覆写的上一份定义（复用同一个 entry，原注册的 disposer 仍能继续生效）。
      previous.disposeLegacy = registerLegacyConversationNode(previous.definition);
      extensions.set(kind, previous);
    }
    notify();
  };
}

/** 按 item 的 kind（extension 节点取 nodeType）解析渲染归属；未注册返回 null。 */
export function resolveConversationNode(item: TimelineItem): ConversationNodeBinding | null {
  const kind = item.kind === 'extension' ? item.nodeType : item.kind;
  if (isBuiltinConversationNodeKind(kind)) return { source: 'builtin', kind };
  const entry = extensions.get(kind);
  return entry ? { source: 'extension', kind, definition: entry.definition } : null;
}