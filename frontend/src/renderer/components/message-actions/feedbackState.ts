import { useSyncExternalStore } from 'react';
import {
  deleteFeedback, feedbackKey, listFeedback, putFeedback,
  type FeedbackItem, type FeedbackResult, type FeedbackPutBody,
} from './feedbackClient';

export type ConversationLoadState = 'idle' | 'loading' | 'ready' | 'error';

export interface FeedbackView {
  readonly items: Readonly<Record<string, FeedbackItem>>;
  readonly conversations: Readonly<Record<string, ConversationLoadState>>;
  readonly errors: Readonly<Record<string, string>>;
  /** Messages with a mutation in flight, keyed like `items`. */
  readonly pending: Readonly<Record<string, true>>;
}

const INITIAL: FeedbackView = Object.freeze({
  items: {}, conversations: {}, errors: {}, pending: {},
});

/**
 * Per-conversation feedback cache, shared by every message row.
 *
 * One list read seeds all rows in a conversation (the DSH controller's
 * `ensure`); mutations are optimistic only in `pending`, never in `items` —
 * the stored version is what the next compare-and-set compares against.
 */
export class FeedbackState {
  private view: FeedbackView = INITIAL;
  private readonly listeners = new Set<() => void>();
  private readonly loading = new Map<string, Promise<void>>();

  getSnapshot = (): FeedbackView => this.view;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  item(conversationId: string, messageId: string): FeedbackItem | undefined {
    return this.view.items[feedbackKey(conversationId, messageId)];
  }

  isPending(conversationId: string, messageId: string): boolean {
    return this.view.pending[feedbackKey(conversationId, messageId)] === true;
  }

  loadState(conversationId: string): ConversationLoadState {
    return this.view.conversations[conversationId] ?? 'idle';
  }

  error(conversationId: string): string | undefined {
    return this.view.errors[conversationId];
  }

  /** Read one conversation's judgments once; concurrent callers share the request. */
  ensure(apiBaseUrl: string, conversationId: string): Promise<void> {
    const state = this.loadState(conversationId);
    if (state === 'ready') return Promise.resolve();
    const inFlight = this.loading.get(conversationId);
    if (inFlight) return inFlight;
    const promise = this.load(apiBaseUrl, conversationId).finally(() => this.loading.delete(conversationId));
    this.loading.set(conversationId, promise);
    return promise;
  }

  private async load(apiBaseUrl: string, conversationId: string): Promise<void> {
    this.publish({ conversations: { ...this.view.conversations, [conversationId]: 'loading' } });
    const result = await listFeedback(apiBaseUrl, conversationId);
    if (!result.ok) {
      this.publish({
        conversations: { ...this.view.conversations, [conversationId]: 'error' },
        errors: { ...this.view.errors, [conversationId]: result.message },
      });
      return;
    }
    const items: Record<string, FeedbackItem> = { ...this.view.items };
    for (const key of Object.keys(items)) {
      if (items[key]!.conversation_id === conversationId) delete items[key];
    }
    for (const item of result.items) items[feedbackKey(item.conversation_id, item.message_id)] = item;
    const errors = { ...this.view.errors };
    delete errors[conversationId];
    this.publish({
      items,
      conversations: { ...this.view.conversations, [conversationId]: 'ready' },
      errors,
    });
  }

  /** Replace the cached item (or drop it) without a request. */
  apply(item: FeedbackItem | null, conversationId: string, messageId: string): void {
    const key = feedbackKey(conversationId, messageId);
    const items = { ...this.view.items };
    if (item) items[key] = item;
    else delete items[key];
    this.publish({ items });
  }

  async rate(
    apiBaseUrl: string,
    payload: FeedbackPutBody,
  ): Promise<FeedbackResult> {
    const key = feedbackKey(payload.conversation_id, payload.message_id);
    await this.ensure(apiBaseUrl, payload.conversation_id);
    this.publish({ pending: { ...this.view.pending, [key]: true } });
    try {
      const result = await putFeedback(apiBaseUrl, payload);
      if (result.ok) this.apply(result.item, payload.conversation_id, payload.message_id);
      else if (result.code === 'version-conflict') this.apply(result.current, payload.conversation_id, payload.message_id);
      return result;
    } finally {
      const pending = { ...this.view.pending };
      delete pending[key];
      this.publish({ pending });
    }
  }

  async retract(
    apiBaseUrl: string,
    conversationId: string,
    messageId: string,
  ): Promise<{ ok: boolean; message?: string }> {
    const current = this.item(conversationId, messageId);
    if (!current) return { ok: true };
    const key = feedbackKey(conversationId, messageId);
    this.publish({ pending: { ...this.view.pending, [key]: true } });
    try {
      const result = await deleteFeedback(apiBaseUrl, conversationId, messageId, current.version);
      if (result.ok) {
        this.apply(null, conversationId, messageId);
        return { ok: true };
      }
      if (result.code === 'version-conflict') {
        this.apply(result.current, conversationId, messageId);
        return { ok: false, message: result.message };
      }
      if (result.code === 'missing') {
        this.apply(null, conversationId, messageId);
        return { ok: true };
      }
      return { ok: false, message: result.message };
    } finally {
      const pending = { ...this.view.pending };
      delete pending[key];
      this.publish({ pending });
    }
  }

  /** Test hook: drop all cached state (also used when the backend base URL changes). */
  reset(): void {
    this.loading.clear();
    this.view = INITIAL;
    this.notify();
  }

  private publish(patch: Partial<FeedbackView>): void {
    this.view = Object.freeze({ ...this.view, ...patch });
    this.notify();
  }

  private notify(): void {
    for (const listener of this.listeners) {
      try { listener(); } catch (error) { console.error('[feedback] subscriber threw:', error); }
    }
  }
}

export const feedbackState = new FeedbackState();

export function useFeedbackItem(conversationId: string, messageId: string): FeedbackItem | undefined {
  const view = useSyncExternalStore(feedbackState.subscribe, feedbackState.getSnapshot, feedbackState.getSnapshot);
  return view.items[feedbackKey(conversationId, messageId)];
}

export function useFeedbackRuntime(conversationId: string): {
  state: ConversationLoadState;
  error: string | undefined;
  reload: (apiBaseUrl: string) => void;
} {
  const view = useSyncExternalStore(feedbackState.subscribe, feedbackState.getSnapshot, feedbackState.getSnapshot);
  return {
    state: view.conversations[conversationId] ?? 'idle',
    error: view.errors[conversationId],
    reload: (apiBaseUrl: string) => { void feedbackState.ensure(apiBaseUrl, conversationId); },
  };
}

export function useFeedbackPending(conversationId: string, messageId: string): boolean {
  const view = useSyncExternalStore(feedbackState.subscribe, feedbackState.getSnapshot, feedbackState.getSnapshot);
  return view.pending[feedbackKey(conversationId, messageId)] === true;
}