import type { ReactNode } from 'react';
import { getSlotDeclaration, renderSlot, useSlotsVersion } from './SlotRegistry';

export interface SlotOutletProps {
  name: string;
  /** Props forwarded to every component registered in the slot. */
  props?: Record<string, unknown>;
  /** Shown only while the slot has no registration. */
  fallback?: ReactNode;
}

/**
 * Live slot outlet. Subscribes to the registry so a registration/unregistration
 * performed after mount is reflected immediately; a removed registration is no
 * longer part of the element list, so React unmounts that instance.
 */
export function SlotOutlet({ name, props, fallback = null }: SlotOutletProps) {
  useSlotsVersion();
  // Fail loud for an undeclared slot instead of silently rendering nothing.
  getSlotDeclaration(name);
  return <>{renderSlot(name, props) ?? fallback}</>;
}