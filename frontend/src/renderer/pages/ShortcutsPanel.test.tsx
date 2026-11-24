import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ShortcutsPanel from './ShortcutsPanel';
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
    state = {
      bindings: body.bindings,
      revision: `rev-${++version}`,
      updated_at: version,
    };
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

async function renderPanel(): Promise<ReactTestRenderer> {
  let view!: ReactTestRenderer;
  await act(async () => { view = create(<ShortcutsPanel apiBaseUrl="http://127.0.0.1:8765" />); });
  return view;
}

/** Records a combo for the first binding of a known action label. */
async function changeBinding(
  view: ReactTestRenderer,
  label: { 'aria-label': string },
  native: Partial<KeyboardEvent>,
): Promise<void> {
  act(() => { view.root.findByProps(label).props.onClick(); });
  const event = { ...native, nativeEvent: native, preventDefault: vi.fn(), stopPropagation: vi.fn() };
  await act(async () => { view.root.findByProps(label).props.onKeyDown(event); });
}

async function changePaletteBinding(view: ReactTestRenderer): Promise<void> {
  // Ctrl+Alt+U is free in SHORTCUTS and is not a reserved combo.
  await changeBinding(view, { 'aria-label': '修改「搜索与命令」的第 1 组快捷键' }, {
    key: 'u', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false,
    isComposing: false, keyCode: 85,
  });
}

async function changeNewTaskBinding(view: ReactTestRenderer): Promise<void> {
  await changeBinding(view, { 'aria-label': '修改「新任务」的第 1 组快捷键' }, {
    key: 'n', ctrlKey: true, altKey: true, metaKey: false, shiftKey: false,
    isComposing: false, keyCode: 78,
  });
}

function buttonWithText(view: ReactTestRenderer, text: string) {
  return view.root.findAllByType('button').find((button) => button.children.includes(text));
}

function conflictRow(view: ReactTestRenderer, action: string) {
  return view.root.findAll((node) => node.props?.['data-conflict-action'] === action)[0];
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

describe('ShortcutsPanel keybindings CAS', () => {
  it('keeps the local edit on 409 and reloads the file instead of overwriting another window', async () => {
    const view = await renderPanel();
    // The other window saves after this panel read revision rev-1.
    state = { bindings: { palette: ['Ctrl+P'], newTask: ['Ctrl+N'] }, revision: 'rev-2', updated_at: 2 };

    await changePaletteBinding(view);

    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+N']);
    expect(state.bindings.palette).toEqual(['Ctrl+P']);
    expect(JSON.stringify(view.toJSON())).toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('用本机改动重试保存');
    // The pending local preference stays in the localStorage cache.
    expect(cachedBindings().palette).toEqual(['Ctrl+Alt+U']);

    const reload = buttonWithText(view, '重新加载');
    expect(reload).toBeDefined();
    await act(async () => { reload!.props.onClick(); });

    const reloaded = cachedBindings();
    expect(reloaded.palette).toEqual(['Ctrl+P']);
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('已重新加载 keybindings.json');
    expect(state.bindings.palette).toEqual(['Ctrl+P']);
    act(() => view.unmount());
  });

  it('retries a first-create race without conflicts when the file only has defaults plus another edit', async () => {
    state = { bindings: {}, revision: null, updated_at: -1 };
    const view = await renderPanel();
    // Window one creates the file with the defaults plus its palette edit
    // after this panel mounted and read revision null.
    state = {
      bindings: { palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+N'], settings: ['Ctrl+,'] },
      revision: 'rev-2',
      updated_at: 2,
    };

    await changeNewTaskBinding(view);

    expect(writes.at(-1)?.expected).toBeNull();
    expect(state.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(JSON.stringify(view.toJSON())).toContain('保存冲突');

    const retry = buttonWithText(view, '用本机改动重试保存');
    expect(retry).toBeDefined();
    await act(async () => { retry!.props.onClick(); });

    // newTask is replayed on the latest file; the defaults window one wrote
    // are the same values this window already saw, so no conflict row appears.
    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+Alt+U']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings).toEqual({
      palette: ['Ctrl+Alt+U'],
      newTask: ['Ctrl+Alt+N'],
      settings: ['Ctrl+,'],
    });
    expect(JSON.stringify(view.toJSON())).not.toContain('data-keybindings-replay-conflict');
    expect(JSON.stringify(view.toJSON())).toContain('其他窗口的修改已保留');
    expect(cachedBindings().palette).toEqual(['Ctrl+Alt+U']);
    expect(cachedBindings().newTask).toEqual(['Ctrl+Alt+N']);
    act(() => view.unmount());
  });

  it('on retry after 409 keeps changes from both windows for two different actions', async () => {
    const view = await renderPanel();
    // Window one changes the palette while this window is about to change newTask.
    state = { bindings: { palette: ['Ctrl+P'], newTask: ['Ctrl+N'] }, revision: 'rev-2', updated_at: 2 };

    await changeNewTaskBinding(view);

    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(state.bindings.palette).toEqual(['Ctrl+P']);
    expect(JSON.stringify(view.toJSON())).toContain('保存冲突');

    const retry = buttonWithText(view, '用本机改动重试保存');
    expect(retry).toBeDefined();
    await act(async () => { retry!.props.onClick(); });

    // The retry reads rev-2 and writes only newTask on top of it.
    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(writes.at(-1)?.bindings.palette).toEqual(['Ctrl+P']);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(cachedBindings().palette).toEqual(['Ctrl+P']);
    expect(cachedBindings().newTask).toEqual(['Ctrl+Alt+N']);
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('其他窗口的修改已保留');
    act(() => view.unmount());
  });

  it('replays an unbind after 409 without dropping another window edit', async () => {
    const view = await renderPanel();
    state = { bindings: { palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] }, revision: 'rev-2', updated_at: 2 };

    const clear = view.root.findByProps({ 'aria-label': '清除「搜索与命令」的第 1 组快捷键' });
    await act(async () => { clear.props.onClick(); });

    expect(writes.at(-1)?.expected).toBe('rev-1');
    expect(JSON.stringify(view.toJSON())).toContain('保存冲突');

    const retry = buttonWithText(view, '用本机改动重试保存');
    await act(async () => { retry!.props.onClick(); });

    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(writes.at(-1)?.bindings.palette).toEqual([]);
    expect(writes.at(-1)?.bindings.newTask).toEqual(['Ctrl+Alt+N']);
    expect(state.bindings).toEqual({ palette: [], newTask: ['Ctrl+Alt+N'] });
    act(() => view.unmount());
  });

  it('asks per action when both windows changed the same shortcut, and adopts the file value', async () => {
    const view = await renderPanel();
    state = { bindings: { palette: ['Ctrl+P'], newTask: ['Ctrl+N'] }, revision: 'rev-2', updated_at: 2 };
    await changePaletteBinding(view);

    const retry = buttonWithText(view, '用本机改动重试保存');
    await act(async () => { retry!.props.onClick(); });

    const row = conflictRow(view, 'palette');
    expect(row).toBeDefined();
    const rowText = JSON.stringify(view.toJSON());
    expect(rowText).toContain('搜索与命令');
    expect(rowText).toContain('本机：');
    expect(rowText).toContain('Ctrl+Alt+U');
    expect(rowText).toContain('文件：');
    expect(rowText).toContain('Ctrl+P');
    const apply = buttonWithText(view, '按选择保存');
    expect(apply?.props.disabled).toBe(true);
    expect(state.bindings.palette).toEqual(['Ctrl+P']);

    const keepFile = row.findAllByType('button').find((button) => button.children.includes('采用文件'));
    expect(keepFile).toBeDefined();
    act(() => { keepFile!.props.onClick(); });
    expect(buttonWithText(view, '按选择保存')?.props.disabled).toBe(false);

    const writesBefore = writes.length;
    await act(async () => { buttonWithText(view, '按选择保存')!.props.onClick(); });

    // Nothing to write: the only intent was resolved to the file value.
    expect(writes.length).toBe(writesBefore);
    expect(state.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });
    expect(cachedBindings().palette).toEqual(['Ctrl+P']);
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('已按选择保存');
    act(() => view.unmount());
  });

  it('lets the user keep the local value for a conflicted action', async () => {
    const view = await renderPanel();
    state = { bindings: { palette: ['Ctrl+P'], newTask: ['Ctrl+N'] }, revision: 'rev-2', updated_at: 2 };
    await changePaletteBinding(view);
    await act(async () => { buttonWithText(view, '用本机改动重试保存')!.props.onClick(); });

    const row = conflictRow(view, 'palette');
    const keepLocal = row.findAllByType('button').find((button) => button.children.includes('保留本机'));
    act(() => { keepLocal!.props.onClick(); });
    await act(async () => { buttonWithText(view, '按选择保存')!.props.onClick(); });

    expect(writes.at(-1)?.expected).toBe('rev-2');
    expect(state.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+N'] });
    expect(cachedBindings().palette).toEqual(['Ctrl+Alt+U']);
    expect(JSON.stringify(view.toJSON())).not.toContain('保存冲突');
    expect(JSON.stringify(view.toJSON())).toContain('已按选择保存');
    act(() => view.unmount());
  });
});