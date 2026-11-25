// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useLegacyLocaleSurface } from './useLegacyLocaleSurface';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

function Probe({ onRef }: { onRef(value: HTMLDivElement | null): void }) {
  const attach = useLegacyLocaleSurface<HTMLDivElement>();
  return <div ref={(element) => { onRef(element); attach(element); }} data-probe="">通知级别</div>;
}

describe('useLegacyLocaleSurface', () => {
  let root: Root | undefined;
  let container: HTMLDivElement | undefined;
  afterEach(() => {
    if (root) act(() => root?.unmount());
    root = undefined;
    container?.remove();
    container = undefined;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('is a no-op adapter: no observer, no locale subscription, no DOM rewrite', async () => {
    const observers: MutationObserver[] = [];
    class ObserverSpy {
      constructor() { observers.push(this as unknown as MutationObserver); }
      observe(): void { /* never allowed */ }
      disconnect(): void { /* never allowed */ }
    }
    vi.stubGlobal('MutationObserver', ObserverSpy);
    vi.stubGlobal('localStorage', { getItem: (key: string) => key === 'atlas.preference.locale' ? 'en-US' : null, setItem: () => undefined });
    const addEventListener = vi.spyOn(window, 'addEventListener');
    const refs: Array<HTMLDivElement | null> = [];
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    await act(async () => { root?.render(<Probe onRef={(value) => refs.push(value)} />); });

    expect(refs.at(-1)).toBe(container.firstElementChild);
    expect(container.textContent).toBe('通知级别');
    expect(observers).toHaveLength(0);
    const localeSubscriptions = addEventListener.mock.calls.filter(([type]) => type === 'atlas:locale-change');
    expect(localeSubscriptions).toHaveLength(0);

    await act(async () => { root?.unmount(); });
    root = undefined;
    // Unmount is safe without any disposer because the hook never acquired a resource.
    expect(observers).toHaveLength(0);
  });
});