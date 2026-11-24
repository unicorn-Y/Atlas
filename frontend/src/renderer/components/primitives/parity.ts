/**
 * DSH `packages/client/ui-primitives` → Atlas parity ledger.
 *
 * Source of truth: `packages/client/ui-primitives/src/index.ts` at
 * `master=2e39e704` (read-only tree in
 * `.worktrees/_dsh-final-src-20261120`). Every exported symbol from that index
 * gets exactly one row here, so "we checked the list" is a testable claim:
 * `primitives.test.ts` asserts coverage, uniqueness and that every `aligned`
 * row names a module the primitives index actually exports.
 *
 * Status vocabulary:
 * - `aligned` — same responsibility, implemented (or re-exported) here.
 * - `native-alternative` — Atlas solves it with its own surface; no port wanted.
 * - `deferred` — real gap, deliberately out of Wave 8 (with the reason).
 */

export type PrimitiveStatus = 'aligned' | 'native-alternative' | 'deferred';

export interface PrimitiveParityRow {
  /** Symbol name as exported by DSH's `ui-primitives` index. */
  name: string;
  status: PrimitiveStatus;
  /** Atlas owner path, relative to `frontend/src/renderer`. */
  atlas: string;
  note?: string;
}

export const PRIMITIVE_PARITY: readonly PrimitiveParityRow[] = [
  // ----- interactive controls ------------------------------------------------
  { name: 'Button', status: 'aligned', atlas: 'components/primitives/Button.tsx', note: 'ui/Button variants + sizes' },
  { name: 'Checkbox', status: 'aligned', atlas: 'components/primitives/Checkbox.tsx' },
  { name: 'Switch', status: 'aligned', atlas: 'components/primitives/Switch.tsx' },
  { name: 'SegmentedControl', status: 'aligned', atlas: 'components/primitives/SegmentedControl.tsx' },
  { name: 'SegmentedTabs', status: 'aligned', atlas: 'components/primitives/SegmentedTabs.tsx' },
  { name: 'Pill', status: 'aligned', atlas: 'components/primitives/Pill.tsx' },
  { name: 'Tag', status: 'aligned', atlas: 'components/primitives/Tag.tsx' },
  { name: 'Input', status: 'aligned', atlas: 'components/primitives/Input.tsx' },
  { name: 'InlineEditor', status: 'aligned', atlas: 'components/primitives/InlineEditor.tsx' },
  { name: 'DisclosureRow', status: 'aligned', atlas: 'components/primitives/DisclosureRow.tsx' },
  { name: 'StateDot', status: 'aligned', atlas: 'components/primitives/StateDot.tsx' },
  { name: 'ShortcutKeys', status: 'aligned', atlas: 'components/primitives/ShortcutKeys.tsx' },
  { name: 'Toast', status: 'aligned', atlas: 'components/primitives/Toast.tsx' },
  { name: 'Tooltip', status: 'aligned', atlas: 'components/primitives/Tooltip.tsx', note: 're-exports ui/Tooltip Tip with portal + collision' },
  { name: 'Menu', status: 'aligned', atlas: 'components/primitives/Menu.tsx', note: 'Radix dropdown, roving focus, typeahead' },
  { name: 'MenuSurface', status: 'aligned', atlas: 'components/primitives/Menu.tsx', note: 'MenuContent portal surface' },
  { name: 'MenuGroup', status: 'aligned', atlas: 'components/primitives/Menu.tsx', note: 'MenuLabel/MenuSeparator group structure' },
  { name: 'MenuItemButton', status: 'aligned', atlas: 'components/primitives/Menu.tsx', note: 'MenuItem' },
  { name: 'MENU_TRANSITION_MS', status: 'native-alternative', atlas: 'components/primitives/Menu.tsx', note: 'Radix owns enter/exit timing' },
  { name: 'observeStickyMenuGroups', status: 'deferred', atlas: '—', note: 'sticky section headers inside long menus' },
  { name: 'Modal', status: 'aligned', atlas: 'components/primitives/Dialog.tsx', note: 'ui/Dialog (Radix) owns focus trap + escape' },
  { name: 'HoverCard', status: 'aligned', atlas: 'components/primitives/HoverCard.tsx' },
  { name: 'HoverCardGroup', status: 'deferred', atlas: '—', note: 'shared dwell across a row of cards (DSH group grace)' },
  { name: 'usePointerGrace', status: 'native-alternative', atlas: 'components/primitives/HoverCard.tsx', note: '90ms hide grace keeps the card reachable' },
  { name: 'PathLabel', status: 'aligned', atlas: 'components/primitives/PathLabel.tsx' },
  { name: 'fileSizeText', status: 'aligned', atlas: 'components/primitives/clipboard.ts' },
  { name: 'writeClipboard', status: 'aligned', atlas: 'components/primitives/clipboard.ts' },
  { name: 'useClipboardCopy', status: 'aligned', atlas: 'components/primitives/clipboard.ts' },
  { name: 'useAnchoredMaxHeight', status: 'aligned', atlas: 'components/primitives/dismiss.ts' },
  { name: 'useDismissOnOutsidePointer', status: 'aligned', atlas: 'components/primitives/dismiss.ts' },
  { name: 'focusWithoutRing', status: 'aligned', atlas: 'components/primitives/focusRing.ts' },
  { name: 'isMobileDevice', status: 'aligned', atlas: 'components/primitives/focusRing.ts' },
  { name: 'pointerModality', status: 'aligned', atlas: 'ui/inputModality.ts' },
  { name: 'closeTopModal', status: 'aligned', atlas: 'components/primitives/Dialog.tsx', note: 'Radix Dialog modal layer stack; no manual stack to maintain' },
  { name: 'isBehindModal', status: 'aligned', atlas: 'components/primitives/Dialog.tsx', note: 'Radix Dialog makes the background inert' },
  { name: 'modalSelector', status: 'aligned', atlas: 'components/primitives/Dialog.tsx', note: 'Radix Dialog marks its content role=dialog' },
  { name: 'useModalLayer', status: 'aligned', atlas: 'components/primitives/Dialog.tsx', note: 'Radix Dialog owns the layer lifecycle' },

  // ----- read-only / informational DSH atoms with native equivalents --------
  { name: 'UserMessageBubble', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'TextShimmer', status: 'native-alternative', atlas: 'components/Mark.tsx', note: 'Mark working pulse' },
  { name: 'AnimatedRows', status: 'deferred', atlas: '—', note: 'row enter/exit animation; no Atlas surface needs it yet' },
  { name: 'useRowDragPreview', status: 'deferred', atlas: '—', note: 'drag preview is owned by the pane drag implementation' },
  { name: 'ZoomControls', status: 'deferred', atlas: '—', note: 'document viewer zoom lives in the browser/document panel' },
  { name: 'DOCUMENT_ZOOM', status: 'deferred', atlas: '—', note: 'zoom constants live with the document viewer' },
  { name: 'MarqueeText', status: 'deferred', atlas: '—', note: 'hover marquee for clipped labels; no current call site' },
  { name: 'useHoverMarquee', status: 'deferred', atlas: '—', note: 'hover marquee for clipped labels; no current call site' },
  { name: 'RiskConfirmation', status: 'native-alternative', atlas: 'components/approval/ApprovalCard.tsx' },
  { name: 'ConnectionIndicator', status: 'native-alternative', atlas: 'components/ConnectionRecovery.tsx' },
  { name: 'FishLogo', status: 'native-alternative', atlas: 'components/Mark.tsx', note: 'Atlas brand mark, not the DSH fish' },
  { name: 'FISH_LOGO_PATH', status: 'native-alternative', atlas: 'components/Mark.tsx' },
  { name: 'FISH_LOGO_VIEWBOX', status: 'native-alternative', atlas: 'components/Mark.tsx' },
  { name: 'BrandWordmark', status: 'native-alternative', atlas: 'components/Mark.tsx' },
  { name: 'PermissionIconAutoReviewMedium', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconAutoReviewRegular', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconFullAccessMedium', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconFullAccessRegular', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconReadOnlyMedium', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconReadOnlyRegular', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconWorkspaceWriteMedium', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'PermissionIconWorkspaceWriteRegular', status: 'native-alternative', atlas: 'components/approval/pendingApproval.ts' },
  { name: 'ReferenceIconMedium', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'lucide iconography' },
  { name: 'ReferenceIconRegular', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'LinkIconMedium', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'LinkIconRegular', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'classifyLinkPath', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'localFileTarget / workspaceFileTarget' },
  { name: 'FileTypeIcon', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'classifyFileType', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'fileExtension', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'UserTextRun', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'UserTextRunProps', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'ReferenceChip', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'ReferenceChipProps', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'DraggableImage', status: 'deferred', atlas: '—', note: 'native OS file drag out is not implemented' },
  { name: 'ImageLightbox', status: 'native-alternative', atlas: 'components/message-actions/ImagePreview.tsx' },
  { name: 'QuotePreview', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'selection toolbar quoting' },
  { name: 'formatQuoteText', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },

  // ----- code / markdown / tool-output blocks -------------------------------
  { name: 'CodeBlock', status: 'aligned', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'FenceCodeBlock', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'Streamdown fence renderer' },
  { name: 'FenceMathBlock', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'Streamdown math plugin' },
  { name: 'JsonBlock', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx', note: 'JSON fence rendered as code' },
  { name: 'JsonTree', status: 'deferred', atlas: '—', note: 'tool JSON is rendered as formatted code today' },
  { name: 'TerminalBlock', status: 'native-alternative', atlas: 'shell/panels/TerminalPanel.tsx', note: 'real xterm terminal panel' },
  { name: 'CommandText', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'ReadBlock', status: 'native-alternative', atlas: 'components/ConversationActivity.tsx', note: 'tool step summary card' },
  { name: 'DEFAULT_READ_MAX_LINES', status: 'native-alternative', atlas: 'components/ConversationActivity.tsx' },
  { name: 'DiffBlock', status: 'native-alternative', atlas: 'shell/panels/ChangesPanel.tsx' },
  { name: 'DEFAULT_DIFF_MAX_LINES', status: 'native-alternative', atlas: 'shell/panels/ChangesPanel.tsx' },
  { name: 'diffTotals', status: 'native-alternative', atlas: 'shell/panels/diffReview.tsx' },
  { name: 'DEFAULT_TERMINAL_MAX_LINES', status: 'native-alternative', atlas: 'shell/panels/TerminalPanel.tsx' },
  { name: 'SearchBlock', status: 'native-alternative', atlas: 'shell/SessionList.tsx' },
  { name: 'DEFAULT_SEARCH_MAX_LINES', status: 'native-alternative', atlas: 'shell/SessionList.tsx' },
  { name: 'WebBlock', status: 'native-alternative', atlas: 'shell/panels/BrowserPanel.tsx' },
  { name: 'MarkdownText', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'Streamdown MarkdownBody' },
  { name: 'extractMarkdownPlainText', status: 'native-alternative', atlas: 'components/timeline.ts' },
  { name: 'MarkdownDelegateProvider', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'Streamdown Components map' },
  { name: 'useMarkdownDelegate', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'DetailDocument', status: 'native-alternative', atlas: 'shell/panels/document-preview/' },
  { name: 'detailDocumentState', status: 'native-alternative', atlas: 'shell/panels/document-preview/' },
  { name: 'useDetailDocumentLabels', status: 'native-alternative', atlas: 'shell/panels/document-preview/' },
  { name: 'CODE_HIGHLIGHT_EXTENSIONS', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx', note: 'rehype-highlight' },
  { name: 'languageForPath', status: 'native-alternative', atlas: 'components/message-actions/CodeBlock.tsx' },
  { name: 'useCodeHighlighter', status: 'native-alternative', atlas: 'components/ConversationMessage.tsx' },
  { name: 'relativeTime', status: 'aligned', atlas: 'services/api.ts' },
  { name: 'isDarwinDesktop', status: 'deferred', atlas: '—', note: 'platform detection belongs to the main process (W8-4)' },
  { name: 'observeComposition', status: 'native-alternative', atlas: 'components/primitives/InlineEditor.tsx', note: 'IME guard in each editor' },

  // ----- settings / artwork / icons ----------------------------------------
  {
    name: 'SettingsForm', status: 'deferred', atlas: '—',
    note: 'settings screens are bespoke; extracting a generic form model is a separate project',
  },
  { name: 'SettingsSecretField', status: 'deferred', atlas: '—', note: 'settings field chrome is bespoke to each settings panel' },
  { name: 'SettingsValueField', status: 'deferred', atlas: '—', note: 'settings field chrome is bespoke to each settings panel' },
  { name: 'SettingsFormModel', status: 'deferred', atlas: '—', note: 'generic settings form model awaits a dedicated refactor' },
  { name: 'settingsNumberField', status: 'deferred', atlas: '—', note: 'generic settings form model awaits a dedicated refactor' },
  { name: 'settingsTextField', status: 'deferred', atlas: '—', note: 'generic settings form model awaits a dedicated refactor' },
  { name: 'PluginArtworkTerminal', status: 'deferred', atlas: '—', note: 'decorative plugin artwork' },
  { name: 'PluginArtworkLoop', status: 'deferred', atlas: '—', note: 'decorative plugin artwork' },
  { name: 'PluginArtworkSubagent', status: 'deferred', atlas: '—', note: 'decorative plugin artwork' },
  { name: 'PluginArtworkSearch', status: 'deferred', atlas: '—', note: 'decorative plugin artwork' },
  { name: 'PluginArtworkDefault', status: 'deferred', atlas: '—', note: 'decorative plugin artwork' },
  { name: 'GuideArtworkBrowser', status: 'deferred', atlas: '—', note: 'decorative onboarding artwork' },
  { name: 'GuideArtworkFiles', status: 'deferred', atlas: '—', note: 'decorative onboarding artwork' },
  { name: 'icons/*', status: 'native-alternative', atlas: 'lucide-react', note: 'Atlas uses lucide directly instead of a private icon set' },
];

/** Names of primitives this folder actually exports (`index.ts`). */
export const EXPORTED_PRIMITIVES: ReadonlySet<string> = new Set([
  'Button', 'Checkbox', 'Switch', 'SegmentedControl', 'SegmentedTabs', 'Pill', 'Tag',
  'Input', 'Textarea', 'InlineEditor', 'DisclosureRow', 'StateDot', 'ShortcutKeys',
  'Toast', 'Tooltip', 'TooltipProvider', 'Menu', 'MenuTrigger', 'MenuContent',
  'MenuLabel', 'MenuItem', 'MenuSeparator', 'Dialog', 'Modal', 'HoverCard',
  'Popover', 'PopoverTrigger', 'PopoverContent', 'PopoverAnchor', 'PathLabel',
  'IconButton', 'Field', 'Kbd',
  'writeClipboard', 'useClipboardCopy', 'fileSizeText', 'useDismissOnOutsidePointer',
  'useAnchoredMaxHeight', 'useEscapeToDismiss', 'focusWithoutRing', 'isMobileDevice',
  'placeOverlay', 'clampAxis', 'anchoredMaxHeight', 'shortenPath', 'FOCUS_RING',
  'rovingIndex', 'isRovingKey',
]);

/** Counts by status; the test pins these so a status cannot silently drift. */
export function parityCounts(rows: readonly PrimitiveParityRow[] = PRIMITIVE_PARITY): Record<PrimitiveStatus, number> {
  return rows.reduce<Record<PrimitiveStatus, number>>((counts, row) => {
    counts[row.status] += 1;
    return counts;
  }, { aligned: 0, 'native-alternative': 0, deferred: 0 });
}