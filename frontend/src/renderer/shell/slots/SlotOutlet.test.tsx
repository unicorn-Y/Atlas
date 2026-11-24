// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SlotOutlet } from './SlotOutlet';
import { SlotRegistry } from './ownership';
import { useSlotRegistration, type SlotRender } from './useSlotRegistration';
import { cleanup, mount } from '../../components/primitives/testUtils';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

type Context = { label: string };
const registryOf = (...values: Array<[string, string, number]>) => {
  const registry = new SlotRegistry<SlotRender<Context>>();
  for (const [key, text, order] of values) {
    registry.register(key, (context) => <p data-key={key}>{context.label}:{text}</p>, { owner: 'test', order });
  }
  return registry;
};

describe('SlotOutlet', () => {
  it('renders every entry in order inside one labelled region', () => {
    const registry = registryOf(['late', 'L', 200], ['early', 'E', 10]);
    const { container } = mount(<SlotOutlet registry={registry} context={{ label: 'conv' }} label="扩展" />);
    const region = container.querySelector('[data-slot-outlet]')!;
    expect(region.getAttribute('aria-label')).toBe('扩展');
    expect([...container.querySelectorAll('p')].map((node) => node.dataset.key)).toEqual(['early', 'late']);
    expect(container.textContent).toContain('conv:E');
  });

  it('renders nothing for an empty registry', () => {
    const registry = new SlotRegistry<SlotRender<Context>>();
    const { container } = mount(<SlotOutlet registry={registry} context={{ label: 'conv' }} />);
    expect(container.firstElementChild).toBeNull();
  });

  it('isolates one crashing entry while its neighbour keeps rendering', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const registry = registryOf(['good', 'ok', 10]);
    registry.register('bad', () => { throw new Error('slot boom'); }, { owner: 'test', order: 20 });
    const { container } = mount(<SlotOutlet registry={registry} context={{ label: 'conv' }} />);
    expect(container.textContent).toContain('conv:ok');
    expect(container.querySelector('[data-slot-error="bad"]')!.textContent).toContain('slot boom');
  });

  it('reflects registrations and disposals live', () => {
    const registry = new SlotRegistry<SlotRender<Context>>();
    const { container } = mount(<SlotOutlet registry={registry} context={{ label: 'live' }} />);
    expect(container.firstElementChild).toBeNull();
    let dispose: () => void = () => undefined;
    act(() => { dispose = registry.register('added', () => <p>刚注册</p>, { owner: 'test' }); });
    expect(container.textContent).toContain('刚注册');
    act(() => dispose());
    expect(container.firstElementChild).toBeNull();
  });
});

describe('useSlotRegistration', () => {
  it('registers on mount, uses the latest render, and unregisters on unmount', () => {
    const registry = new SlotRegistry<SlotRender<Context>>();
    function Extension({ text }: { text: string }) {
      useSlotRegistration(registry, 'seat', (context) => <p>{context.label}:{text}</p>, { owner: 'ext' });
      return null;
    }
    const first = mount(<><Extension text="v1" /><SlotOutlet registry={registry} context={{ label: 'x' }} /></>);
    expect(first.container.textContent).toBe('x:v1');
    act(() => first.root.render(<><Extension text="v2" /><SlotOutlet registry={registry} context={{ label: 'x' }} /></>));
    expect(first.container.textContent).toBe('x:v2');
    // Unmounting the extension removes its seat, while the outlet stays empty.
    act(() => first.root.render(<SlotOutlet registry={registry} context={{ label: 'x' }} />));
    expect(registry.has('seat')).toBe(false);
    expect(first.container.firstElementChild).toBeNull();
  });

  it('does not register while disabled and cleans up on unmount', () => {
    const registry = new SlotRegistry<SlotRender<Context>>();
    function Extension({ enabled }: { enabled: boolean }) {
      useSlotRegistration(registry, 'seat', () => <p>enabled</p>, { owner: 'ext', enabled });
      return null;
    }
    const { root } = mount(<Extension enabled={false} />);
    expect(registry.has('seat')).toBe(false);
    act(() => root.render(<Extension enabled />));
    expect(registry.has('seat')).toBe(true);
    cleanup();
    expect(registry.has('seat')).toBe(false);
  });

});