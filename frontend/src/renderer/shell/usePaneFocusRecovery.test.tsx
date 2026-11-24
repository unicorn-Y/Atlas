// @vitest-environment happy-dom
import { act, useRef, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it } from 'vitest';
import { usePaneFocusRecovery } from './usePaneFocusRecovery';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let root: Root | null = null;
let container: HTMLDivElement | null = null;

function Harness({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  usePaneFocusRecovery(ref, 'pane');
  return <div ref={ref} tabIndex={-1} data-pane="test">{children}</div>;
}

function render(node: ReactNode): void {
  if (!root || !container) {
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
  }
  act(() => root!.render(<Harness>{node}</Harness>));
}

async function flush(): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  root = null;
  container?.remove();
  container = null;
});

describe('usePaneFocusRecovery', () => {
  it('returns focus and the input selection to the replacement node with the same key', async () => {
    render(<input key="a" data-focus-key="filter" aria-label="筛选" defaultValue="abcdef" />);
    const input = document.querySelector<HTMLInputElement>('input')!;
    act(() => { input.focus(); input.setSelectionRange(2, 4); });
    expect(document.activeElement).toBe(input);

    render(<input key="b" data-focus-key="filter" aria-label="筛选" defaultValue="abcdef" />);
    await flush();

    const next = document.querySelector<HTMLInputElement>('input')!;
    expect(next).not.toBe(input);
    expect(document.activeElement).toBe(next);
    expect(next.selectionStart).toBe(2);
    expect(next.selectionEnd).toBe(4);
  });

  it('focuses the pane container when the original control has no replacement', async () => {
    render(<input data-focus-key="search" aria-label="搜索" />);
    const input = document.querySelector<HTMLInputElement>('input')!;
    act(() => input.focus());

    render(<p>结果已刷新</p>);
    await flush();

    expect(document.activeElement).toBe(document.querySelector('[data-pane="test"]'));
  });

  it('does not take focus back once the user moved to another region', async () => {
    render(<><input data-focus-key="search" aria-label="搜索" /><button type="button">外部</button></>);
    const input = document.querySelector<HTMLInputElement>('input')!;
    act(() => input.focus());

    const outside = document.createElement('button');
    document.body.append(outside);
    act(() => outside.focus());

    render(<p>结果已刷新</p>);
    await flush();

    expect(document.activeElement).toBe(outside);
    outside.remove();
  });
});