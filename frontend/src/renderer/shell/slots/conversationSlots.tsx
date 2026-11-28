import { t } from '../../services/i18n';
import type { ReactNode } from 'react';
import { SlotRegistry } from './ownership';
import { SlotOutlet } from './SlotOutlet';
import type { SlotRender } from './useSlotRegistration';

/** What a conversation-flow extension sees; deliberately small and serializable. */
export interface ConversationSlotContext {
  conversationId: string;
  apiBaseUrl: string;
  connected: boolean;
}

export interface ConversationSlotDefinition {
  id: string;
  /** Visible label, used for the entry's error card. */
  label: string;
  order?: number;
  render: SlotRender<ConversationSlotContext>;
}

/**
 * Seats offered inside the message thread for client extensions (cards under
 * the transcript). Registration is owner-scoped: the disposer removes exactly
 * what it registered, and a second owner of the same id is refused instead of
 * silently shadowing the first.
 */
export const conversationSlots = new SlotRegistry<SlotRender<ConversationSlotContext>>();

const labels = new Map<string, string>();

export function registerConversationSlot(owner: string, definition: ConversationSlotDefinition): () => void {
  const dispose = conversationSlots.register(definition.id, definition.render, {
    owner,
    order: definition.order ?? 100,
  });
  labels.set(definition.id, definition.label);
  return () => {
    dispose();
    if (!conversationSlots.has(definition.id)) labels.delete(definition.id);
  };
}

/** Remove every conversation seat an extension left behind. */
export function unregisterConversationSlots(owner: string): number {
  const removed = conversationSlots.unregisterOwner(owner);
  for (const key of [...labels.keys()]) if (!conversationSlots.has(key)) labels.delete(key);
  return removed;
}

export function ConversationSlotOutlet({ conversationId, apiBaseUrl, connected }: ConversationSlotContext): ReactNode {
  return <SlotOutlet
    registry={conversationSlots}
    context={{ conversationId, apiBaseUrl, connected }}
    label={t("对话流扩展插槽")}
    nameOf={(key) => labels.get(key) ?? key}
    className="mx-auto w-[min(760px,100%)]"
  />;
}