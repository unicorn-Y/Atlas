/**
 * Atlas UI primitives aligned with DSH `packages/client/ui-primitives`.
 *
 * Import from this barrel in new UI work; `parity.ts` records what is covered,
 * what Atlas solves natively, and what is deliberately deferred.
 */

export { Button, type ButtonProps } from './Button';
export { Checkbox, type CheckboxProps } from './Checkbox';
export { Switch, type SwitchProps } from './Switch';
export { SegmentedControl, type SegmentedControlProps, type SegmentedOption } from './SegmentedControl';
export { SegmentedTabs, type SegmentedTabsProps, type SegmentedTab } from './SegmentedTabs';
export { Pill, type PillProps } from './Pill';
export { Tag, type TagProps, type TagTone } from './Tag';
export { Input, Textarea, type InputProps, type TextareaProps } from './Input';
export { Field, fieldDescribedBy, fieldErrorId, fieldHintId, fieldInvalid, type FieldProps } from './Field';
export { InlineEditor, type InlineEditorProps } from './InlineEditor';
export { DisclosureRow, type DisclosureRowProps } from './DisclosureRow';
export { StateDot, type StateDotProps, type StateDotState } from './StateDot';
export { ShortcutKeys, type ShortcutKeysProps } from './ShortcutKeys';
export { Toast, type ToastProps, type ToastAction } from './Toast';
export { IconButton, type IconButtonProps } from './IconButton';
export { PathLabel, shortenPath, type PathLabelProps } from './PathLabel';

export { Dialog, Modal } from './Dialog';
export { Menu, MenuTrigger, MenuContent, MenuLabel, MenuItem, MenuSeparator } from './Menu';
export { Kbd } from './Kbd';

export { HoverCard, type HoverCardProps } from './HoverCard';
export { Popover, PopoverTrigger, PopoverContent, PopoverAnchor, type PopoverContentProps } from './Popover';
export { Tooltip, TooltipProvider } from './Tooltip';
export type { TooltipSide, OverlayPlacement, OverlayPlacementInput } from './Tooltip';

export { placeOverlay, clampAxis, anchoredMaxHeight, OVERLAY_MARGIN } from './overlayPlacement';
export type { OverlaySide, AnchorRect } from './overlayPlacement';
export { useDismissOnOutsidePointer, useAnchoredMaxHeight, useEscapeToDismiss } from './dismiss';
export {
  FOCUS_RING, FOCUS_RING_INSET, isEditableTarget, isRovingKey, rovingIndex,
  focusWithoutRing, isMobileDevice, type RovingKey,
} from './focusRing';
export { writeClipboard, useClipboardCopy, fileSizeText, type ClipboardCopyState } from './clipboard';
export { PRIMITIVE_PARITY, EXPORTED_PRIMITIVES, parityCounts, type PrimitiveParityRow, type PrimitiveStatus } from './parity';