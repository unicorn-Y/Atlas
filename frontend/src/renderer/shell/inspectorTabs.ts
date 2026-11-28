import { localizeTable } from '../services/i18n';
import type { ReactNode } from 'react';
import type { InspectorSlotId } from '../theme/tokens';

export type InspectorTabContext = { conversationId: string; apiBaseUrl: string; connected: boolean; workspace?: string | null; onToast: (text: string) => void };
export type InspectorTabDefinition = { id: string; label: string; wide?: boolean; render: (context: InspectorTabContext) => ReactNode; /** Lower numbers appear first; ties keep registration order. */ order?: number; description?: string; /** Extension that owns this tab; enables scoped cleanup and duplicate detection. */ owner?: string };

/** Registry metadata for the core tabs W7-3 converges under one token vocabulary. */
export interface InspectorTabSlot {
  id: string;
  label: string;
  wide?: boolean;
  group: 'analysis' | 'review' | 'execution' | 'planning' | 'preview';
  /** Design-token slot used by theme/tokens.ts; absent means the base Inspector theme. */
  tokenSlot?: InspectorSlotId;
  description?: string;
}

const BUILTIN_TABS = new Set(['tabs', 'overview', 'artifacts', 'deliverables', 'activity', 'trajectory', 'goals', 'stats', 'approvals', 'changes', 'rollout', 'android', 'files', 'treemap', 'preview', 'canvas', 'specs', 'terminal', 'browser', 'pluginui', 'context', 'history', 'processes', 'dashboard', 'inbox']);
const extensionTabs = new Map<string, InspectorTabDefinition>();
/** Owner of each registered tab id, so a second extension cannot silently shadow the first. */
const extensionOwners = new Map<string, string>();

/**
 * The five tabs with an explicit token slot: statistics, approval audit,
 * trajectory, plan/goal and file preview. This is metadata only — terminal
 * stays owned by W7-4 and is intentionally not registered here.
 */
const TAB_SLOTS: readonly InspectorTabSlot[] = localizeTable([
  { id: 'stats', label: '统计', wide: true, group: 'analysis', tokenSlot: 'stats', description: '本次运行的用量、时长与工具统计' },
  { id: 'approvals', label: '审批审计', wide: true, group: 'review', tokenSlot: 'approvals', description: '审批历史与常驻授权' },
  { id: 'trajectory', label: '轨迹', wide: true, group: 'execution', tokenSlot: 'trajectory', description: '按 Turn 展开的工具调用、耗时与错误' },
  { id: 'goals', label: '计划目标', wide: true, group: 'planning', tokenSlot: 'goals', description: 'Plan Mode 步骤、轮次预算与暂停/继续' },
  { id: 'preview', label: '预览', wide: true, group: 'preview', tokenSlot: 'preview', description: '工作区文件预览' },
]);

export function registerInspectorTab(definition: InspectorTabDefinition): () => void {
  if (!definition.id.trim() || BUILTIN_TABS.has(definition.id)) throw new Error(`Inspector tab id is empty or reserved: ${definition.id}`);
  const owner = definition.owner?.trim() ?? '';
  const previousOwner = extensionOwners.get(definition.id) ?? '';
  // Same-owner re-registration is an update (Wave 7 behavior). A different
  // extension taking the id is a mistake that would leak the first tab's
  // cleanup and hide its panel; refuse it and name the owner.
  if (owner && previousOwner && previousOwner !== owner) throw new Error(`Inspector tab id is already owned by ${previousOwner}: ${definition.id}`);
  extensionTabs.set(definition.id, definition);
  if (owner) extensionOwners.set(definition.id, owner);
  else extensionOwners.delete(definition.id);
  return () => {
    if (extensionTabs.get(definition.id) !== definition) return;
    extensionTabs.delete(definition.id);
    extensionOwners.delete(definition.id);
  };
}

/** Register under a mandatory owner; the tidier call site for extensions. */
export function registerInspectorTabScoped(owner: string, definition: Omit<InspectorTabDefinition, 'owner'>): () => void {
  const name = owner.trim();
  if (!name) throw new Error('Inspector tab owner must not be empty');
  return registerInspectorTab({ ...definition, owner: name });
}

/** Drop every tab an extension owns, even if it lost its disposer on unload. */
export function unregisterInspectorTabsFor(owner: string): number {
  let removed = 0;
  for (const [id, definition] of extensionTabs) {
    if (definition.owner !== owner) continue;
    extensionTabs.delete(id);
    extensionOwners.delete(id);
    removed += 1;
  }
  return removed;
}

/** Owner of one extension tab, or undefined for built-ins and unowned registrations. */
export const getInspectorTabOwner = (id: string): string | undefined => extensionOwners.get(id);

export const listInspectorTabs = () => [...extensionTabs.values()]
  .sort((left, right) => (left.order ?? 100) - (right.order ?? 100));

export const getInspectorTab = (id: string) => extensionTabs.get(id);

export const listInspectorTabSlots = (): readonly InspectorTabSlot[] => TAB_SLOTS;

export const getInspectorTabSlot = (id: string): InspectorTabSlot | undefined => TAB_SLOTS.find((slot) => slot.id === id);

export const isBuiltinInspectorTab = (id: string): boolean => BUILTIN_TABS.has(id);

/**
 * Builds the tab strip the Inspector renders: core labels come from the slot
 * registry when one exists, and extension tabs append in registration order.
 */
export function composeInspectorTabs(base: ReadonlyArray<readonly [string, string]>, extensions: readonly InspectorTabDefinition[]): Array<[string, string]> {
  const tabs: Array<[string, string]> = base.map(([id, label]) => {
    const slot = getInspectorTabSlot(id);
    return [id, slot?.label ?? label];
  });
  for (const extension of extensions) tabs.push([extension.id, extension.label]);
  return tabs;
}