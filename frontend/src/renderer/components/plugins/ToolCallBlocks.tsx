/**
 * Plugin-side tool-call block surface.
 *
 * Atlas has no `components/conversation/ToolCallBlocks.tsx`; normal tool rows
 * are rendered directly by `ConversationActivity.StepLine` (and the full card
 * by `tool-cards/ToolExecutionCard`). This module is the plugin UI equivalent
 * and the single import a future ToolCallBlocks/MessageThread integration
 * needs:
 *
 *   import { PluginUiToolCallSlot } from '../plugins/ToolCallBlocks';
 *   ...
 *   <PluginUiToolCallSlot step={step} toolCallId={step.id} />
 *
 * `PluginUiToolCallSlot` reads apiBaseUrl/activeConversationId from the store
 * and renders nothing unless the Step carries `_meta.ui.resourceUri` and a
 * matching, available plugin surface.
 */
export {
  default as PluginUiToolCallBlock,
  PluginUiToolCallSlot,
  loadPluginUiSurfaces,
  matchPluginUiSurface,
  parsePluginUiToolResultMeta,
  pluginUiToolCallDecision,
  pluginUiToolResultMetaFromStep,
  resetPluginUiSurfaceCache,
} from './PluginUiToolCallBlock';
export type {
  PluginUiSurfaceSummary,
  PluginUiToolCallBlockProps,
  PluginUiToolCallDecision,
  PluginUiToolResultMeta,
  PluginUiToolStepLike,
} from './PluginUiToolCallBlock';
