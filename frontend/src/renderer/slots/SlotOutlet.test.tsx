// @vitest-environment happy-dom
import { act, useEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { declareSlot, registerSlot } from './SlotRegistry';
import { SlotOutlet } from './SlotOutlet';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: string[] = [];
const unmounted: string[] = [];

function makeProbe(name: string) {
  function Probe() {
    useEffect(() => {
      mounted.push(name);
      return () => {
        unmounted.push(name);
      };
    }, []);
    return <span>{name}</span>;
  }
  return Probe;
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  mounted.length = 0;
  unmounted.length = 0;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe('SlotOutlet lifecycle', () => {
  it('renders a registration added after mount and unmounts it when disposed', async () => {
    declareSlot('outlet.live', { kind: 'single', scope: 'unit' });
    const First = makeProbe('first');
    await act(async () => {
      root.render(<SlotOutlet name="outlet.live" fallback={<em>empty</em>} />);
    });
    expect(container.textContent).toBe('empty');

    let dispose: () => void = () => undefined;
    await act(async () => {
      dispose = registerSlot('outlet.live', { id: 'extension', component: First });
    });
    expect(container.textContent).toBe('first');
    expect(mounted).toEqual(['first']);

    await act(async () => dispose());
    expect(container.textContent).toBe('empty');
    expect(unmounted).toEqual(['first']);
  });

  it('replaces a single registration by id without retaining the old instance', async () => {
    declareSlot('outlet.replace', { kind: 'single', scope: 'unit' });
    const Old = makeProbe('old');
    const Fresh = makeProbe('fresh');

    await act(async () => {
      root.render(<SlotOutlet name="outlet.replace" />);
    });
    await act(async () => {
      registerSlot('outlet.replace', { id: 'owner', component: Old });
    });
    expect(container.textContent).toBe('old');

    await act(async () => {
      registerSlot('outlet.replace', { id: 'owner', component: Fresh });
    });
    expect(container.textContent).toBe('fresh');
    expect(mounted).toEqual(['old', 'fresh']);
    expect(unmounted).toEqual(['old']);
  });

  it('keeps list entries independent: disposing one leaves the other mounted', async () => {
    declareSlot('outlet.list', { kind: 'list', scope: 'unit' });
    const A = makeProbe('A');
    const B = makeProbe('B');
    let disposeA: () => void = () => undefined;
    let disposeB: () => void = () => undefined;

    await act(async () => {
      root.render(<SlotOutlet name="outlet.list" fallback={<em>empty</em>} />);
    });
    await act(async () => {
      disposeA = registerSlot('outlet.list', { id: 'a', component: A });
      disposeB = registerSlot('outlet.list', { id: 'b', component: B });
    });
    expect(container.textContent).toBe('AB');
    expect(mounted).toEqual(['A', 'B']);

    await act(async () => disposeA());
    expect(container.textContent).toBe('B');
    expect(unmounted).toEqual(['A']);
    expect(mounted).toEqual(['A', 'B']);

    await act(async () => disposeB());
    expect(container.textContent).toBe('empty');
    expect(unmounted).toEqual(['A', 'B']);
  });

  it('does not couple two independent slots', async () => {
    declareSlot('outlet.left', { kind: 'single', scope: 'unit' });
    declareSlot('outlet.right', { kind: 'single', scope: 'unit' });
    const Left = makeProbe('left');
    const Right = makeProbe('right');
    let disposeLeft: () => void = () => undefined;

    await act(async () => {
      root.render(<>
        <SlotOutlet name="outlet.left" fallback={<em>left-empty</em>} />
        <SlotOutlet name="outlet.right" fallback={<em>right-empty</em>} />
      </>);
    });
    await act(async () => {
      disposeLeft = registerSlot('outlet.left', { id: 'l', component: Left });
      registerSlot('outlet.right', { id: 'r', component: Right });
    });
    expect(container.textContent).toBe('leftright');

    await act(async () => disposeLeft());
    expect(container.textContent).toBe('left-emptyright');
    expect(unmounted).toEqual(['left']);
  });
});