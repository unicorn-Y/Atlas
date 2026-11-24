import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  declareSlot,
  getSlotDeclaration,
  registerSlot,
  renderSlot,
  slotSnapshot,
  subscribeSlots,
  slotsVersion,
  unregisterScope,
  unregisterSlot,
} from './SlotRegistry';

const Probe = ({ label }: { label: string }) => <span data-probe>{label}</span>;

function markup(value: unknown): string {
  return renderToStaticMarkup(<>{value}</>);
}

describe('SlotRegistry declarations', () => {
  it('declares single and list slots idempotently and rejects conflicting redeclaration', () => {
    declareSlot('unit.single', { kind: 'single', scope: 'unit', description: 'one occupant' });
    declareSlot('unit.single', { kind: 'single', scope: 'unit', description: 'ignored description' });
    expect(getSlotDeclaration('unit.single')).toEqual({ kind: 'single', scope: 'unit', description: 'one occupant' });

    expect(() => declareSlot('unit.single', { kind: 'list', scope: 'unit' })).toThrow(/already declared as single\/unit/);
    expect(() => declareSlot('unit.single', { kind: 'single', scope: 'other' })).toThrow(/already declared/);

    declareSlot('unit.list', { kind: 'list' });
    expect(getSlotDeclaration('unit.list')).toEqual({ kind: 'list', scope: 'app' });
  });

  it('fails loudly for unknown slots instead of rendering nothing', () => {
    expect(() => renderSlot('unit.unknown')).toThrow(/Unknown slot "unit.unknown"/);
    expect(() => registerSlot('unit.unknown', { id: 'x', component: Probe })).toThrow(/Unknown slot/);
  });
});

describe('SlotRegistry single slots', () => {
  it('keeps the first registration and rejects a different id', () => {
    declareSlot('unit.first-wins', { kind: 'single', scope: 'unit' });
    const dispose = registerSlot('unit.first-wins', { id: 'first', component: () => <b>first</b> });

    expect(markup(renderSlot('unit.first-wins'))).toBe('<b>first</b>');
    expect(() => registerSlot('unit.first-wins', { id: 'second', component: () => <b>second</b> }))
      .toThrow(/single and already occupied by "first"/);
    expect(markup(renderSlot('unit.first-wins'))).toBe('<b>first</b>');

    dispose();
    expect(renderSlot('unit.first-wins')).toBeNull();
    expect(slotSnapshot('unit.first-wins').registrations).toEqual([]);
  });

  it('re-registers the same id in place (HMR-safe) and keeps only the new component', () => {
    declareSlot('unit.replace', { kind: 'single', scope: 'unit' });
    const dispose = registerSlot('unit.replace', { id: 'owner', component: () => <b>old</b> });
    registerSlot('unit.replace', { id: 'owner', component: () => <i>new</i> });

    expect(markup(renderSlot('unit.replace'))).toBe('<i>new</i>');
    expect(slotSnapshot('unit.replace').registrations.map((entry) => entry.id)).toEqual(['owner']);

    dispose();
    expect(renderSlot('unit.replace')).toBeNull();
  });

  it('notifies subscribers on every registration change', () => {
    declareSlot('unit.subscribe', { kind: 'single', scope: 'unit' });
    const versions: number[] = [];
    const unsubscribe = subscribeSlots(() => versions.push(slotsVersion()));
    const dispose = registerSlot('unit.subscribe', { id: 'a', component: Probe });
    expect(versions).toHaveLength(1);
    // Removing an unknown id is a no-op and must not notify.
    expect(unregisterSlot('unit.subscribe', 'missing')).toBe(false);
    expect(versions).toHaveLength(1);
    dispose();
    expect(versions).toHaveLength(2);
    unsubscribe();
    registerSlot('unit.subscribe', { id: 'b', component: Probe });
    expect(versions).toHaveLength(2);
  });
});

describe('SlotRegistry list slots', () => {
  it('renders every entry by order then registration sequence, and unloads one independently', () => {
    declareSlot('unit.list-order', { kind: 'list', scope: 'unit' });
    registerSlot('unit.list-order', { id: 'b', component: () => <i>b</i>, order: 10 });
    const disposeA = registerSlot('unit.list-order', { id: 'a', component: () => <b>a</b>, order: 0 });
    registerSlot('unit.list-order', { id: 'c', component: () => <u>c</u>, order: 0 });

    expect(markup(renderSlot('unit.list-order'))).toBe('<b>a</b><u>c</u><i>b</i>');
    expect(slotSnapshot('unit.list-order').registrations.map((entry) => entry.id)).toEqual(['a', 'c', 'b']);

    disposeA();
    expect(markup(renderSlot('unit.list-order'))).toBe('<u>c</u><i>b</i>');

    registerSlot('unit.list-order', { id: 'c', component: () => <u>c2</u>, order: 0 });
    expect(markup(renderSlot('unit.list-order'))).toBe('<u>c2</u><i>b</i>');
    expect(slotSnapshot('unit.list-order').registrations.map((entry) => entry.id)).toEqual(['c', 'b']);
  });

  it('keeps two independent extensions isolated', () => {
    declareSlot('unit.ext-a', { kind: 'list', scope: 'unit' });
    declareSlot('unit.ext-b', { kind: 'list', scope: 'unit' });
    const disposeA = registerSlot('unit.ext-a', { id: 'a', component: () => <span>a</span> });
    registerSlot('unit.ext-b', { id: 'b', component: () => <span>b</span> });

    expect(markup(renderSlot('unit.ext-a'))).toBe('<span>a</span>');
    expect(markup(renderSlot('unit.ext-b'))).toBe('<span>b</span>');

    disposeA();
    expect(renderSlot('unit.ext-a')).toBeNull();
    expect(markup(renderSlot('unit.ext-b'))).toBe('<span>b</span>');
  });
});

describe('SlotRegistry scope cascade', () => {
  it('unloads only the registrations declared in the removed scope', () => {
    declareSlot('unit.scope-a', { kind: 'list', scope: 'alpha' });
    declareSlot('unit.scope-b', { kind: 'list', scope: 'beta' });
    registerSlot('unit.scope-a', { id: 'a1', component: Probe });
    registerSlot('unit.scope-a', { id: 'a2', component: Probe });
    registerSlot('unit.scope-b', { id: 'b1', component: Probe });

    expect(unregisterScope('alpha')).toBe(2);
    expect(renderSlot('unit.scope-a')).toBeNull();
    expect(markup(renderSlot('unit.scope-b'))).not.toBe('');

    // The declaration survives, so the extension can register again after reload.
    expect(getSlotDeclaration('unit.scope-a')).toMatchObject({ kind: 'list', scope: 'alpha' });
    registerSlot('unit.scope-a', { id: 'a3', component: Probe });
    expect(markup(renderSlot('unit.scope-a'))).not.toBe('');
    expect(unregisterScope('missing')).toBe(0);
  });
});