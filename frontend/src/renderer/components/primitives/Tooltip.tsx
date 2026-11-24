/**
 * Tooltip primitive: the app-wide `Tip` (anchor-preserving Radix tooltip with
 * portal, shortcut keycaps and viewport-aware collision) plus the pure
 * placement contract used by popovers and hover cards.
 *
 * Render inside `TooltipProvider` (App.tsx mounts one at the root); nested
 * providers are safe, so embedded surfaces may add their own.
 */
export { Tip as Tooltip, TooltipProvider } from '../../ui/Tooltip';
export { placeOverlay, clampAxis, anchoredMaxHeight, OVERLAY_MARGIN } from './overlayPlacement';
export type { OverlaySide as TooltipSide, OverlayPlacement, OverlayPlacementInput } from './overlayPlacement';