// @vitest-environment happy-dom
import { act, useState, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Layout, {
  DEFAULT_LEFT_WIDTH, DEFAULT_RIGHT_WIDTH, LAYOUT_STORAGE_KEY, clampPanelWidth, layoutShortcutFor,
  parseDeepLinkHash, readLayoutState, resizePanelFromDrag, shouldIgnoreLayoutShortcut, writeLayoutState, type LayoutState,
} from './Layout';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: ReactNode) {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  act(() => root.render(element));
  return { container, root };
}
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  localStorage.clear();
  window.location.hash = '';
  vi.restoreAllMocks();
});
beforeEach(() => localStorage.clear());

function Harness({ onDispatch }: { onDispatch?: (collapsed: boolean, side: 'left' | 'right') => void }) {
  const [state, setState] = useState<LayoutState>(() => readLayoutState());
  return <Layout
    leftWidth={state.leftWidth} rightWidth={state.rightWidth}
    leftCollapsed={state.leftCollapsed} rightCollapsed={state.rightCollapsed}
    onLeftWidthChange={(leftWidth) => setState((current) => ({ ...current, leftWidth }))}
    onRightWidthChange={(rightWidth) => setState((current) => ({ ...current, rightWidth }))}
    onLeftCollapsedChange={(leftCollapsed) => { setState((current) => ({ ...current, leftCollapsed })); onDispatch?.(leftCollapsed, 'left'); }}
    onRightCollapsedChange={(rightCollapsed) => { setState((current) => ({ ...current, rightCollapsed })); onDispatch?.(rightCollapsed, 'right'); }}
    left={<div data-testid="left-rail" style={{ width: state.leftWidth }}>left</div>}
    right={<aside data-testid="right-rail">right</aside>}>
    <main data-testid="main">main</main>
  </Layout>;
}

const pointer = (type: string, x: number) => {
  if (typeof PointerEvent !== 'undefined') return new PointerEvent(type, { bubbles: true, cancelable: true, clientX: x, button: 0, pointerId: 1 });
  const event = new MouseEvent(type, { bubbles: true, cancelable: true, clientX: x, button: 0 });
  Object.defineProperty(event, 'pointerId', { value: 1 });
  return event;
};

const stored = (): LayoutState => JSON.parse(localStorage.getItem(LAYOUT_STORAGE_KEY) ?? '{}') as LayoutState;

describe('layout width rules', () => {
  it('clamps left and right widths to min/max and the viewport', () => {
    expect(clampPanelWidth('left', 100, 1400)).toBe(180);
    expect(clampPanelWidth('left', 9999, 1400)).toBe(430);
    expect(clampPanelWidth('left', 9999, 600)).toBe(300);
    expect(clampPanelWidth('right', 100, 1400)).toBe(260);
    expect(clampPanelWidth('right', 9999, 1400)).toBe(760);
    expect(clampPanelWidth('right', 9999, 600)).toBe(396);
    expect(clampPanelWidth('left', Number.NaN, 1400)).toBe(180);
  });

  it('moves the rails in the expected direction while dragging', () => {
    expect(resizePanelFromDrag('left', 238, 300, 350, 1400)).toBe(288);
    expect(resizePanelFromDrag('right', 340, 800, 750, 1400)).toBe(390);
    expect(resizePanelFromDrag('left', 238, 300, 0, 1400)).toBe(180);
    expect(resizePanelFromDrag('right', 340, 800, 1400, 1400)).toBe(260);
  });

  it('reads and writes the persisted layout, tolerating corrupt storage', () => {
    writeLayoutState({ leftWidth: 300, rightWidth: 420, leftCollapsed: true, rightCollapsed: false });
    expect(stored().leftWidth).toBe(300);
    expect(readLayoutState()).toMatchObject({ leftWidth: 300, rightWidth: 420, leftCollapsed: true, rightCollapsed: false });
    localStorage.setItem(LAYOUT_STORAGE_KEY, '{not json');
    expect(readLayoutState()).toMatchObject({ leftWidth: DEFAULT_LEFT_WIDTH, rightWidth: DEFAULT_RIGHT_WIDTH });
  });

  it('parses deep links with and without a turn number', () => {
    expect(parseDeepLinkHash('#/c/abc_123/t/7')).toEqual({ conversationId: 'abc_123', turnNumber: 7 });
    expect(parseDeepLinkHash('#/c/abc-123')).toEqual({ conversationId: 'abc-123' });
    expect(parseDeepLinkHash('/c/abc/t/0')).toEqual({ conversationId: 'abc' });
    expect(parseDeepLinkHash('#/c/a%2Fb')).toBeNull();
    expect(parseDeepLinkHash('#/x/abc')).toBeNull();
    expect(parseDeepLinkHash('')).toBeNull();
  });

  it('recognises only the two layout shortcuts and ignores editors', () => {
    expect(layoutShortcutFor({ key: 'b', ctrlKey: true, metaKey: false, shiftKey: false, altKey: false })).toBe('toggle-left');
    expect(layoutShortcutFor({ key: 'B', ctrlKey: false, metaKey: true, shiftKey: true, altKey: false })).toBe('toggle-right');
    expect(layoutShortcutFor({ key: 'b', ctrlKey: true, metaKey: false, shiftKey: false, altKey: true })).toBeNull();
    expect(layoutShortcutFor({ key: 'b', ctrlKey: false, metaKey: false, shiftKey: false, altKey: false })).toBeNull();
    expect(layoutShortcutFor({ key: 'k', ctrlKey: true, metaKey: false, shiftKey: false, altKey: false })).toBeNull();
    const editable = document.createElement('div');
    editable.setAttribute('contenteditable', 'true');
    const editor = document.createElement('div');
    editor.className = 'monaco-editor';
    expect(shouldIgnoreLayoutShortcut(editable)).toBe(true);
    expect(shouldIgnoreLayoutShortcut(editor)).toBe(true);
    expect(shouldIgnoreLayoutShortcut(document.createElement('div'))).toBe(false);
  });
});

describe('Layout component', () => {
  it('toggles both rails with Ctrl/Cmd+B and Ctrl/Cmd+Shift+B', () => {
    const onDispatch = vi.fn();
    const { container } = mount(<Harness onDispatch={onDispatch} />);
    expect(container.querySelector('[data-testid="left-rail"]')).toBeTruthy();
    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'b', ctrlKey: true, bubbles: true, cancelable: true })); });
    expect(onDispatch).toHaveBeenLastCalledWith(true, 'left');
    expect(container.querySelector('[data-testid="left-rail"]')).toBeNull();
    expect(container.querySelector('[aria-label="展开左侧栏"]')).toBeTruthy();
    expect(stored().leftCollapsed).toBe(true);
    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'b', ctrlKey: true, shiftKey: true, bubbles: true, cancelable: true })); });
    expect(onDispatch).toHaveBeenLastCalledWith(true, 'right');
    expect(stored().rightCollapsed).toBe(true);
  });

  it('stops the legacy bubble shortcut from also firing on the same press', () => {
    const bubble = vi.fn();
    const listener = () => bubble();
    window.addEventListener('keydown', listener);
    mount(<Harness />);
    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'b', ctrlKey: true, bubbles: true, cancelable: true })); });
    window.removeEventListener('keydown', listener);
    expect(bubble).not.toHaveBeenCalled();
  });

  it('resizes the left rail by dragging and persists the clamped width', () => {
    const { container } = mount(<Harness />);
    const handle = container.querySelector<HTMLElement>('[aria-label="拖动调整左侧栏宽度"]');
    expect(handle).toBeTruthy();
    const start = window.innerWidth / 2;
    act(() => { handle!.dispatchEvent(pointer('pointerdown', start)); });
    act(() => { window.dispatchEvent(pointer('pointermove', start + 60)); });
    act(() => { window.dispatchEvent(pointer('pointerup', start + 60)); });
    expect(stored().leftWidth).toBe(DEFAULT_LEFT_WIDTH + 60);
    act(() => { handle!.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })); });
    expect(stored().leftWidth).toBe(DEFAULT_LEFT_WIDTH);
  });

  it('resizes the right rail too, starting from its measured width', () => {
    const { container } = mount(<Harness />);
    const right = container.querySelector<HTMLElement>('[data-testid="right-rail"]')!.parentElement!;
    vi.spyOn(right, 'getBoundingClientRect').mockReturnValue({ width: 500, height: 600, top: 0, left: 0, right: 500, bottom: 600, x: 0, y: 0, toJSON: () => ({}) } as DOMRect);
    const handle = container.querySelector<HTMLElement>('[aria-label="拖动调整右侧栏宽度"]')!;
    const start = window.innerWidth / 2;
    act(() => { handle.dispatchEvent(pointer('pointerdown', start)); });
    act(() => { window.dispatchEvent(pointer('pointermove', start - 40)); });
    act(() => { window.dispatchEvent(pointer('pointerup', start - 40)); });
    expect(stored().rightWidth).toBe(540);
  });

  it('dispatches atlas:navigate for a hash deep link after the parent listeners exist', async () => {
    const navigate = vi.fn();
    window.addEventListener('atlas:navigate', navigate);
    window.location.hash = '#/c/conv-42/t/5';
    mount(<Harness />);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 15)); });
    window.removeEventListener('atlas:navigate', navigate);
    expect(navigate).toHaveBeenCalled();
    const events = navigate.mock.calls.map(([event]) => (event as CustomEvent).detail);
    expect(events).toContainEqual({ target: 'chat-turn', conversationId: 'conv-42', turnNumber: 5 });
  });

  it('supports keyboard width changes on the separator', () => {
    const { container } = mount(<Harness />);
    const handle = container.querySelector<HTMLElement>('[aria-label="拖动调整左侧栏宽度"]')!;
    act(() => { handle.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true })); });
    expect(stored().leftWidth).toBe(DEFAULT_LEFT_WIDTH + 20);
    act(() => { handle.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true, cancelable: true })); });
    expect(stored().leftWidth).toBe(DEFAULT_LEFT_WIDTH);
    void DEFAULT_RIGHT_WIDTH;
  });
});