import { memo, useSyncExternalStore, type ReactNode } from 'react';
import { TimelineRow, type ConversationNodeProps } from '../ConversationActivity';
import { conversationNodeRevision, resolveConversationNode, subscribeConversationNodes } from './nodeRegistry';

export interface ConversationNodeRendererProps extends ConversationNodeProps {
  /** 未注册 kind 的替代内容；默认 null（与 TimelineRow 对未知节点保持一致）。 */
  fallback?: ReactNode;
}

/**
 * Keyed ConversationNode 渲染器：按节点 kind 查注册表，内置 kind 仍由既有权威表渲染，
 * 扩展 kind 走注册的 renderer，未注册返回 fallback/null。调用方以 `key={item.id}` 挂载，
 * 时间线条目引用变化才会重渲染该行，整棵树不会因一次流式 delta 重建。
 */
export const ConversationNodeRenderer = memo(function ConversationNodeRenderer({
  item, context, firstInTurn, last, fallback = null,
}: ConversationNodeRendererProps) {
  // Extension renderers may register after this row mounted; re-resolve when the registry moves.
  useSyncExternalStore(subscribeConversationNodes, conversationNodeRevision, conversationNodeRevision);
  const binding = resolveConversationNode(item);
  if (!binding) return <>{fallback}</>;
  if (binding.source === 'builtin') {
    return <TimelineRow item={item} context={context} firstInTurn={firstInTurn} last={last} />;
  }
  const Renderer = binding.definition.renderer;
  return <Renderer item={item} context={context} firstInTurn={firstInTurn} last={last} />;
});

export default ConversationNodeRenderer;