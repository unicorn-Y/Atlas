// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import type { MutableRefObject } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { usePanelAlive } from './panelLifecycle';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let captured: MutableRefObject<boolean> | undefined;

function Probe(): null {
  captured = usePanelAlive();
  return null;
}

describe('usePanelAlive', () => {
  let root: Root | undefined;
  let container: HTMLDivElement | undefined;
  afterEach(() => {
    if (root) act(() => root?.unmount());
    root = undefined;
    container?.remove();
    container = undefined;
    captured = undefined;
  });

  it('stays true while mounted and flips false on unmount', async () => {
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    await act(async () => { root?.render(<Probe />); });
    expect(captured?.current).toBe(true);
    await act(async () => { root?.unmount(); });
    root = undefined;
    expect(captured?.current).toBe(false);
  });
});