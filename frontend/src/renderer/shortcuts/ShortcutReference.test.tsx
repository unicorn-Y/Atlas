import { act, create, type ReactTestInstance, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ShortcutReference } from './ShortcutReference';
import { KeybindingsProvider } from './useKeybindings';
import ShortcutsPanel from '../pages/ShortcutsPanel';
import type { KeybindingsDocument, KeybindingsMap } from '../services/keybindings';

let state: KeybindingsDocument;
let writes: Array<{ bindings: KeybindingsMap; expected: string | null }>;
let version: number;

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  if (init?.method === 'PUT') {
    const body = JSON.parse(String(init.body)) as { bindings: KeybindingsMap; expected_revision: string | null };
    writes.push({ bindings: body.bindings, expected: body.expected_revision });
    if (body.expected_revision !== state.revision) {
      return response({ detail: 'keybindings.json 已被其他窗口修改，请重新加载后再保存' }, 409);
    }
    state = { bindings: body.bindings, revision: `rev-${++version}`, updated_at: version };
    return response(state);
  }
  return response({
    bindings: state.bindings,
    updated_at: state.revision === null ? -1 : state.updated_at,
    revision: state.revision,
  });
});

function installStorage(): Map<string, string> {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value); },
    removeItem: (key: string) => { values.delete(key); },
    clear: () => values.clear(),
  });
  return values;
}

async function renderReference(onClose = vi.fn()): Promise<ReactTestRenderer> {
  let view!: ReactTestRenderer;
  await act(async () => {
    view = create(<ShortcutReference apiBaseUrl="http://127.0.0.1:8765" onClose={onClose} />);
  });
  return view;
}

async function changeBinding(
  view: ReactTestRenderer,
  label: { 'aria-label': string },
  native: Partial<KeyboardEvent>,
): Promise<void> {
  act(() => { view.root.findByProps(label).props.onClick(); });
  const event = { ...native, nativeEvent: native, preventDefault: vi.fn(), stopPropagation: vi.fn() };
  await act(async () => { view.root.findByProps(label).props.onKeyDown(event); });
}

function buttonWithText(view: ReactTestRenderer, text: string) {
  return view.root.findAllByType('button').find((button) => button.children.includes(text));
}

function cachedBindings(): Record<string, string[]> {
  return JSON.parse(localStorage.getItem('atlas.shortcuts') ?? '{}') as Record<string, string[]>;
}

beforeEach(() => {
  version = 1;
  state = { bindings: { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] }, revision: 'rev-1', updated_at: 1 };
  writes = [];
  vi.stubGlobal('window', new EventTarget());
  installStorage();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('ShortcutReference', () => {
  it('shows the catalog grouped and filters by label or binding', async () => {
    const view = await renderReference();
    const text = JSON.stringify(view.toJSON());
    expect(text).toContain('搜索与命令');
    expect(text).toContain('新任务');
    expect(text).toContain('收起/展开侧边栏');
    expect(text).toContain('打开全屏差异查看器');

    const search = view.root.findByProps({ 'aria-label': '搜索快捷键' });
    act(() => { search.props.onChange({ target: { value: '新任务' } }); });
    const filtered = JSON.stringify(view.toJSON());
    expect(filtered).toContain('新任务');
    expect(filtered).not.toContain('搜索与命令');

    act(() => { search.props.onChange({ target: { value: 'Ctrl+K' } }); });
    const byKey = JSON.stringify(view.toJSON());
    expect(byKey).toContain('搜索与命令');
    expect(byKey).not.toContain('新任务');
    act(() => view.unmount());
  });

  it('records a binding inline and persists it through KeybindingsSync', async () => {
    const view = await renderReference();
    // Ctrl+Alt+U is free in SHORTCUTS and is not a reserved combo.
    await changeBinding(view, { 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }, {
      key: 'u', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false,
      isComposing: false, keyCode: 85,
    });

    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+N']);
    expect(state.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(cachedBindings().palette).toEqual(['Ctrl+Alt+U']);
    expect(JSON.stringify(view.toJSON())).toContain('快捷键已保存到 keybindings.json');
    expect(JSON.stringify(view.toJSON())).not.toContain('按下新组合键');
    act(() => view.unmount());
  });

  it('clears one binding and keeps the rest of the device file', async () => {
    const view = await renderReference();
    const clear = view.root.findByProps({ 'aria-label': '清除「搜索与命令」的第 1 组快捷键' });
    await act(async () => { clear.props.onClick(); });

    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(writes.at(-1)?.bindings.palette).toEqual([]);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+N']);
    expect(state.bindings.palette).toEqual([]);
    expect(cachedBindings().palette).toEqual([]);
    act(() => view.unmount());
  });

  it('surfaces a 409 and replays this window edit on retry without dropping the other window edit', async () => {
    const view = await renderReference();
    // Another window changes newTask after this overlay read rev-1.
    state = { bindings: { palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] }, revision: 'rev-2', updated_at: 2 };

    await changeBinding(view, { 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }, {
      key: 'u', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false,
      isComposing: false, keyCode: 85,
    });
    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(state.bindings.palette).toEqual(['Ctrl+K']);
    expect(JSON.stringify(view.toJSON())).toContain('data-keybindings-conflict');
    expect(JSON.stringify(view.toJSON())).toContain('保存冲突');

    const retry = buttonWithText(view, '用本机改动重试保存');
    expect(retry).toBeDefined();
    await act(async () => { retry!.props.onClick(); });

    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('其他窗口的修改已保留');
    act(() => view.unmount());
  });

  it('restores a single action default and all defaults through the same file write', async () => {
    state = { bindings: { palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] }, revision: 'rev-1', updated_at: 1 };
    const view = await renderReference();
    const restorePalette = view.root.findByProps({ 'aria-label': '恢复「搜索与命令」的默认快捷键' });
    await act(async () => { restorePalette.props.onClick(); });
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+K']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings.palette).toEqual(['Ctrl+K']);

    const resetAll = buttonWithText(view, '全部恢复默认');
    expect(resetAll).toBeDefined();
    await act(async () => { resetAll!.props.onClick(); });
    const written = writes.at(-1)!.bindings;
    expect(written.palette).toEqual(['Ctrl+K']);
    expect(written.newTask).toEqual(['Ctrl+N']);
    expect(written.settings).toEqual(['Ctrl+,']);
    expect(Object.keys(written).length).toBeGreaterThan(30);
    act(() => view.unmount());
  });

  it('closes on Escape while not recording and cancels recording first', async () => {
    const onClose = vi.fn();
    const view = await renderReference(onClose);
    const dialog = view.root.findByProps({ 'aria-labelledby': 'shortcut-reference-title' });

    act(() => { dialog.props.onKeyDown({ key: 'Escape', preventDefault: vi.fn(), stopPropagation: vi.fn() }); });
    expect(onClose).toHaveBeenCalledTimes(1);

    act(() => { view.root.findByProps({ 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }).props.onClick(); });
    const active = view.root.findByProps({ 'aria-label': '修改「搜索与命令」的第 1 组快捷键' });
    await act(async () => {
      active.props.onKeyDown({ key: 'Escape', nativeEvent: { key: 'Escape', isComposing: false }, preventDefault: vi.fn(), stopPropagation: vi.fn() });
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(view.toJSON())).toContain('已取消录入');
    act(() => view.unmount());
  });

  it('keeps the visible Settings entry that asks the host to open the reference', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ShortcutsPanel apiBaseUrl="http://127.0.0.1:8765" />);
    });
    const entry = view.root.findByProps({ 'data-open-shortcut-reference': true });
    const calls: Event[] = [];
    const listener = (event: Event) => { calls.push(event); };
    window.addEventListener('atlas:open-shortcut-reference', listener);
    act(() => { entry.props.onClick(); });
    window.removeEventListener('atlas:open-shortcut-reference', listener);

    expect(calls).toHaveLength(1);
    expect(JSON.stringify(view.toJSON())).toContain('快捷键参考');
    expect(JSON.stringify(view.toJSON())).toContain('打开参考');
    act(() => view.unmount());
  });

  it('marks duplicate and OS-reserved bindings with inline conflict badges', async () => {
    state = { bindings: { palette: ['Ctrl+K'], newTask: ['Ctrl+K'], settings: ['Alt+F4'] }, revision: 'rev-1', updated_at: 1 };
    const view = await renderReference();
    const summary = view.root.findByProps({ 'data-reference-conflict-summary': true });
    expect(summary.children.join('')).toBe('3 项快捷键冲突');
    expect(view.root.findAllByProps({ 'data-reference-conflict': 'duplicate' })).toHaveLength(2);
    expect(view.root.findAllByProps({ 'data-reference-conflict': 'reserved' })).toHaveLength(1);
    act(() => view.unmount());
  });

  it('rejects an OS-reserved chord in the recorder without writing', async () => {
    const view = await renderReference();
    await changeBinding(view, { 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }, {
      key: 'F4', ctrlKey: false, altKey: true, metaKey: false, shiftKey: false, isComposing: false,
    });
    expect(JSON.stringify(view.toJSON())).toContain('系统保留');
    expect(writes).toHaveLength(0);
    expect(state.bindings.palette).toEqual(['Ctrl+K']);
    act(() => view.unmount());
  });

  it('shares one KeybindingsSync between the reference and Settings so sequential edits never self-conflict', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(
        <KeybindingsProvider>
          <div data-surface="overlay"><ShortcutReference apiBaseUrl="http://127.0.0.1:8765" onClose={vi.fn()} /></div>
          <div data-surface="panel"><ShortcutsPanel apiBaseUrl="http://127.0.0.1:8765" /></div>
        </KeybindingsProvider>,
      );
    });
    const surfaces = view.root.findAll((node) => Boolean(node.props?.['data-surface']));
    const overlay = surfaces.find((node) => node.props['data-surface'] === 'overlay')!;
    const panel = surfaces.find((node) => node.props['data-surface'] === 'panel')!;

    async function change(surface: ReactTestInstance, label: { 'aria-label': string }, native: Partial<KeyboardEvent>) {
      act(() => { surface.findByProps(label).props.onClick(); });
      const event = { ...native, nativeEvent: native, preventDefault: vi.fn(), stopPropagation: vi.fn() };
      await act(async () => { surface.findByProps(label).props.onKeyDown(event); });
    }

    // The overlay writes first; the Settings panel must continue from the
    // revision that same save produced instead of replaying its stale one.
    await change(overlay, { 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }, {
      key: 'u', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false, isComposing: false, keyCode: 85,
    });
    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(state.revision).toBe('rev-2');

    await change(panel, { 'aria-label': '修改「新任务」的第 1 组快捷键' }, {
      key: 'n', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false, isComposing: false, keyCode: 78,
    });
    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(state.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(state.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings.settings).toEqual(['Ctrl+,']);
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    act(() => view.unmount());
  });
});