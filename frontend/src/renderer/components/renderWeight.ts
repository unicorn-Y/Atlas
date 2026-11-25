import type { ConversationMessage } from '@atlas/backend-adapter';

/** One render unit represents roughly 512 characters of visible text. */
export const RENDER_WEIGHT_CHARS = 512;
export const TRANSCRIPT_WINDOW_BUDGET = 1200;

/** Raw message text cost, used for bounded suffix selection without mutating stored data. */
export function messageStoreWeight(message: ConversationMessage): number {
  const content = typeof message.content === 'string' ? message.content.length : 0;
  return Math.max(1, Math.ceil(content / RENDER_WEIGHT_CHARS));
}

/** Cost of what MessageThread mounts. Tool results are retained verbatim on collapsed Step rows. */
export function messagePaintWeight(message: ConversationMessage): number {
  if (message.role === 'tool') return 1;
  const metadata = message.metadata && typeof message.metadata === 'object'
    ? message.metadata as Record<string, unknown> : {};
  if (metadata.display_kind === 'structured_component' || metadata.display_kind === 'subtask_activity') return 1;
  const calls = Array.isArray(metadata.tool_calls) ? metadata.tool_calls.length : 0;
  return messageStoreWeight(message) + calls;
}

/** Admit the newest suffix by paint weight; inputs and tool results remain the original objects. */
export function transcriptWindowStart(messages: readonly ConversationMessage[], budget = TRANSCRIPT_WINDOW_BUDGET): number {
  let weight = 0;
  let start = messages.length;
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const next = messagePaintWeight(messages[index]);
    if (start < messages.length && weight + next > budget) break;
    weight += next;
    start = index;
  }
  return start;
}
