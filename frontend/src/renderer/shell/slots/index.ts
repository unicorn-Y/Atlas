/** Slot ownership, error isolation and the conversation-flow outlet. */
export { SlotRegistry, type SlotRegistration, type RegisterOptions, type SlotRegistryOptions } from './ownership';
export { useSlotRegistration, type SlotRender } from './useSlotRegistration';
export { SlotErrorBoundary, type SlotErrorBoundaryProps } from './SlotErrorBoundary';
export { SlotOutlet, SlotContent, type SlotOutletProps } from './SlotOutlet';
export {
  conversationSlots, registerConversationSlot, unregisterConversationSlots,
  ConversationSlotOutlet, type ConversationSlotContext, type ConversationSlotDefinition,
} from './conversationSlots';