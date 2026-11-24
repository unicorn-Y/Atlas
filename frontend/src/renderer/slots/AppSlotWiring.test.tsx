// @vitest-environment happy-dom
import { isValidElement, type ReactElement } from 'react';
import { describe, expect, it } from 'vitest';
import App from '../App';
import DiagnosticsFloatingOverlay from '../components/DiagnosticsFloatingOverlay';
import {
  BUILTIN_DIAGNOSTICS_ID,
  BUILTIN_DIAGNOSTICS_SLOT,
} from './builtinSlots';
import { getSlotDeclaration, registerSlot, renderSlot, slotSnapshot } from './SlotRegistry';
import { SlotOutlet } from './SlotOutlet';

describe('real App entry slot wiring', () => {
  it('renders the application through the single root slot', () => {
    const tree = App();
    expect(isValidElement(tree)).toBe(true);
    expect(tree.type).toBe(SlotOutlet);
    expect(tree.props).toMatchObject({ name: 'app.root' });

    expect(getSlotDeclaration('app.root')).toMatchObject({ kind: 'single', scope: 'root' });
    expect(slotSnapshot('app.root').registrations.map((entry) => entry.id)).toEqual(['atlas.app-root']);

    // A second, different id must be rejected rather than shadowing the app shell.
    expect(() => registerSlot('app.root', { id: 'intruder', component: () => null }))
      .toThrow(/single and already occupied by "atlas.app-root"/);
    expect(slotSnapshot('app.root').registrations.map((entry) => entry.id)).toEqual(['atlas.app-root']);
  });

  it('occupies the builtin diagnostics slot with the existing overlay component', () => {
    expect(getSlotDeclaration(BUILTIN_DIAGNOSTICS_SLOT)).toMatchObject({ kind: 'single', scope: 'root' });
    expect(slotSnapshot(BUILTIN_DIAGNOSTICS_SLOT).registrations.map((entry) => entry.id)).toEqual([BUILTIN_DIAGNOSTICS_ID]);

    const rendered = renderSlot(BUILTIN_DIAGNOSTICS_SLOT, { apiBaseUrl: 'http://127.0.0.1:8765' }) as ReactElement<{ apiBaseUrl: string }>;
    expect(rendered.type).toBe(DiagnosticsFloatingOverlay);
    expect(rendered.props.apiBaseUrl).toBe('http://127.0.0.1:8765');
  });
});