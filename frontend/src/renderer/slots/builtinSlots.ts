import { t } from '../services/i18n';
import DiagnosticsFloatingOverlay from '../components/DiagnosticsFloatingOverlay';
import { declareSlot, registerSlot } from './SlotRegistry';

/**
 * Slot names occupied by Atlas itself. Extensions must use their own names;
 * registering another id into a `single` slot is rejected by the registry.
 */
export const BUILTIN_DIAGNOSTICS_SLOT = 'shell.diagnostics';
export const BUILTIN_DIAGNOSTICS_ID = 'atlas.diagnostics-overlay';

/**
 * Install the built-in shell registrations. Idempotent: safe to call from the
 * App module on every HMR re-evaluation because the same id replaces in place.
 */
export function installBuiltinSlots(): void {
  declareSlot(BUILTIN_DIAGNOSTICS_SLOT, {
    kind: 'single',
    scope: 'root',
    description: t("Atlas 实时调试浮层（Ctrl+Shift+D）"),
  });
  registerSlot(BUILTIN_DIAGNOSTICS_SLOT, {
    id: BUILTIN_DIAGNOSTICS_ID,
    component: DiagnosticsFloatingOverlay,
    order: 0,
  });
}