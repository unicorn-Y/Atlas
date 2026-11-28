import { useCallback, useLayoutEffect, useRef, useSyncExternalStore } from 'react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentRun } from '../../types/runtime';
import {
  conversationProjectionStore,
  projectionEpochForRunId,
  projectionRunFromAgentRun,
  type ConversationProjectionSnapshot,
} from './conversationProjection';

/** Subscribe a component to one conversation's projection (React 18 useSyncExternalStore). */
export function useConversationProjection(conversationId: string): ConversationProjectionSnapshot {
  const subscribe = useCallback(
    (listener: () => void) => conversationProjectionStore.subscribe(conversationId, listener),
    [conversationId],
  );
  const read = useCallback(
    () => conversationProjectionStore.getSnapshot(conversationId),
    [conversationId],
  );
  return useSyncExternalStore(subscribe, read, read);
}

export interface ConversationProjectionFeedInput {
  conversationId: string;
  /** The thread's ordered message list (derived by App from state.conversationMessages). */
  messages: readonly ConversationMessage[];
  /** The conversation's live run; other conversations' background runs are ignored. */
  run?: AgentRun | null;
}

/**
 * Cheap identity for "the message list changed": ids, order and content lengths. The App rebuilds
 * `history` on every parent render, so array identity cannot be used to decide when a snapshot is
 * needed; this signature only changes on an actual history/page/edit change.
 */
function projectionFeedKey(input: ConversationProjectionFeedInput): string {
  const { conversationId, messages, run } = input;
  const epoch = projectionEpochForRunId(run && run.conversationId === conversationId ? run.id : null);
  let contentWeight = 0;
  for (const message of messages) {
    const content = typeof message.content === 'string' ? message.content : '';
    contentWeight = (contentWeight + content.length + String(message.id ?? '').length * 31) % 2_147_483_647;
  }
  const first = messages[0]?.id ?? '';
  const last = messages[messages.length - 1]?.id ?? '';
  return `${conversationId}\u0000${epoch}\u0000${messages.length}\u0000${first}\u0000${last}\u0000${contentWeight}`;
}

/**
 * Keep the conversation projection alive for a mounted thread and return its snapshot.
 *
 * A snapshot is written when the conversation/epoch changes, when the visible history changes
 * (conversation switch or history load), when the projection is missing/stale, or when the store's
 * run advanced past the projection (deltas missed while the thread was unmounted). The WS path in
 * `useAtlasStore.appendEvent` folds later events into the same projection as deltas.
 */
export function useConversationProjectionFeed(input: ConversationProjectionFeedInput): ConversationProjectionSnapshot {
  const projection = useConversationProjection(input.conversationId);
  const latest = useRef(input);
  latest.current = input;
  const feedKey = projectionFeedKey(input);
  const lastFeedKey = useRef('');

  useLayoutEffect(() => {
    const { conversationId, messages, run } = latest.current;
    const matchingRun = run && run.conversationId === conversationId ? run : null;
    const epoch = projectionEpochForRunId(matchingRun?.id);
    const seq = matchingRun?.lastEventSequence ?? 0;
    const needsSnapshot = !projection.hasSnapshot
      || projection.stale
      || projection.epoch !== epoch
      || lastFeedKey.current !== feedKey
      || projection.seq < seq;
    if (!needsSnapshot) return;
    lastFeedKey.current = feedKey;
    conversationProjectionStore.applySnapshot(conversationId, {
      messages,
      run: matchingRun ? projectionRunFromAgentRun(matchingRun) : null,
    }, { seq, epoch });
  }, [feedKey, projection.epoch, projection.hasSnapshot, projection.seq, projection.stale]);

  return projection;
}