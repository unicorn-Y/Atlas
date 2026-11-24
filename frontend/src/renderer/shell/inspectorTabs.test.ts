import { describe, expect, it } from 'vitest';
import {
  composeInspectorTabs, getInspectorTab, getInspectorTabOwner, getInspectorTabSlot, isBuiltinInspectorTab,
  listInspectorTabSlots, listInspectorTabs, registerInspectorTab, registerInspectorTabScoped,
  unregisterInspectorTabsFor,
} from './inspectorTabs';

describe('pluggable inspector tabs', () => {
  it('registers an extension tab and removes only its own registration', () => {
    const first = { id: 'extension:metrics', label: 'Metrics', render: () => null };
    const disposeFirst = registerInspectorTab(first);
    const replacement = { ...first, label: 'Updated metrics' };
    const disposeReplacement = registerInspectorTab(replacement);

    disposeFirst();
    expect(getInspectorTab(first.id)).toBe(replacement);
    expect(listInspectorTabs().some((tab) => tab.id === first.id)).toBe(true);
    disposeReplacement();
    expect(getInspectorTab(first.id)).toBeUndefined();
  });

  it('orders extension tabs by their declared order while keeping ties in registration order', () => {
    const late = registerInspectorTab({ id: 'extension:late', label: 'Late', order: 200, render: () => null });
    const early = registerInspectorTab({ id: 'extension:early', label: 'Early', order: 10, render: () => null });
    try {
      expect(listInspectorTabs().map((tab) => tab.id)).toEqual(['extension:early', 'extension:late']);
    } finally { early(); late(); }
  });

  it('rejects built-in IDs so extensions cannot shadow core panels', () => {
    for (const id of ['files', 'terminal', 'trajectory', 'goals', 'stats', 'approvals', 'preview']) {
      expect(() => registerInspectorTab({ id, label: 'Shadow', render: () => null }), id).toThrow('reserved');
    }
    expect(isBuiltinInspectorTab('terminal')).toBe(true);
    expect(isBuiltinInspectorTab('trajectory')).toBe(true);
  });

  it('registers the five converged slots with token metadata and never claims terminal', () => {
    const slots = listInspectorTabSlots();
    expect(slots.map((slot) => slot.id)).toEqual(['stats', 'approvals', 'trajectory', 'goals', 'preview']);
    for (const slot of slots) {
      expect(slot.label).not.toBe('');
      expect(slot.tokenSlot).toBe(slot.id);
      expect(slot.group).not.toBe('');
    }
    expect(slots.some((slot) => slot.id === 'terminal')).toBe(false);
    expect(getInspectorTabSlot('terminal')).toBeUndefined();
    expect(getInspectorTabSlot('trajectory')?.wide).toBe(true);
  });

  it('composes the tab strip from the slot registry plus extension tabs', () => {
    const dispose = registerInspectorTab({ id: 'extension:extra', label: 'Extra', order: 5, render: () => null });
    try {
      const tabs = composeInspectorTabs([['overview', '旧概览'], ['trajectory', '旧轨迹'], ['terminal', '终端']], listInspectorTabs());
      expect(tabs[0]).toEqual(['overview', '旧概览']);
      // Registered slots win over the legacy label; unregistered built-ins keep theirs.
      expect(tabs[1]).toEqual(['trajectory', '轨迹']);
      expect(tabs[2]).toEqual(['terminal', '终端']);
      expect(tabs.at(-1)).toEqual(['extension:extra', 'Extra']);
    } finally { dispose(); }
  });
});
describe('inspector tab ownership', () => {
  it('refuses a second extension taking an owned id and names the owner', () => {
    const dispose = registerInspectorTabScoped('ext.a', { id: 'extension:owned', label: 'A', render: () => null });
    try {
      expect(() => registerInspectorTabScoped('ext.b', { id: 'extension:owned', label: 'B', render: () => null }))
        .toThrow(/already owned by ext\.a/);
      expect(getInspectorTabOwner('extension:owned')).toBe('ext.a');
      expect(getInspectorTab('extension:owned')?.label).toBe('A');
    } finally { dispose(); }
  });

  it('lets the same owner update its tab and keeps the disposer identity-safe', () => {
    const first = registerInspectorTabScoped('ext.a', { id: 'extension:update', label: '旧', render: () => null });
    const second = registerInspectorTabScoped('ext.a', { id: 'extension:update', label: '新', render: () => null });
    first();
    expect(getInspectorTab('extension:update')?.label).toBe('新');
    second();
    expect(getInspectorTab('extension:update')).toBeUndefined();
    expect(getInspectorTabOwner('extension:update')).toBeUndefined();
  });

  it('drops every owned tab when an extension unloads without disposers', () => {
    registerInspectorTabScoped('ext.bulk', { id: 'extension:bulk-1', label: '一', render: () => null });
    registerInspectorTabScoped('ext.bulk', { id: 'extension:bulk-2', label: '二', render: () => null });
    registerInspectorTabScoped('ext.other', { id: 'extension:other', label: '别家', render: () => null });
    expect(unregisterInspectorTabsFor('ext.bulk')).toBe(2);
    expect(getInspectorTab('extension:bulk-1')).toBeUndefined();
    expect(getInspectorTab('extension:bulk-2')).toBeUndefined();
    expect(getInspectorTab('extension:other')?.label).toBe('别家');
    unregisterInspectorTabsFor('ext.other');
  });

  it('rejects an empty owner for the scoped registration', () => {
    expect(() => registerInspectorTabScoped('  ', { id: 'extension:none', label: '无', render: () => null }))
      .toThrow(/owner/);
  });
});
