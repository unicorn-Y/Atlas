// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import * as primitives from './index';
import { EXPORTED_PRIMITIVES, PRIMITIVE_PARITY, parityCounts } from './parity';

/**
 * The transcription target is `packages/client/ui-primitives/src/index.ts` at
 * `master=2e39e704`. DSH exports 109 distinct symbols on that index (plus the
 * `icons/*` namespace, recorded as one row): 110 rows here, all unique.
 */
describe('ui-primitives parity ledger', () => {
  it('lists every DSH export once and keeps a stable status split', () => {
    const names = PRIMITIVE_PARITY.map((row) => row.name);
    expect(new Set(names).size).toBe(names.length);
    expect(PRIMITIVE_PARITY).toHaveLength(118);
    expect(parityCounts()).toEqual({ aligned: 35, 'native-alternative': 59, deferred: 24 });
  });

  it('resolves every locally implemented aligned row to a real barrel export', () => {
    const localExport: Record<string, string> = {
      MenuSurface: 'MenuContent',
      MenuItemButton: 'MenuItem',
      MenuGroup: 'MenuLabel',
      closeTopModal: 'Dialog',
      isBehindModal: 'Dialog',
      modalSelector: 'Dialog',
      useModalLayer: 'Dialog',
    };
    const exported = new Set(Object.keys(primitives));
    for (const row of PRIMITIVE_PARITY) {
      if (row.status !== 'aligned' || !row.atlas.startsWith('components/primitives/')) continue;
      const symbol = localExport[row.name] ?? row.name;
      expect(exported.has(symbol), `${row.name} → ${symbol}`).toBe(true);
      expect(EXPORTED_PRIMITIVES.has(symbol), `${symbol} missing from EXPORTED_PRIMITIVES`).toBe(true);
    }
  });

  it('keeps every a11y-critical control aligned', () => {
    const critical = [
      'Button', 'Checkbox', 'Switch', 'Input', 'InlineEditor', 'SegmentedControl',
      'SegmentedTabs', 'Tooltip', 'Menu', 'Modal', 'HoverCard', 'Toast', 'DisclosureRow',
    ];
    for (const name of critical) {
      expect(PRIMITIVE_PARITY.find((row) => row.name === name)?.status, name).toBe('aligned');
    }
  });

  it('documents a reason for every deferred row instead of leaving a blank', () => {
    for (const row of PRIMITIVE_PARITY) {
      if (row.status !== 'deferred') continue;
      expect(row.note?.trim().length, row.name).toBeGreaterThan(0);
    }
  });
});