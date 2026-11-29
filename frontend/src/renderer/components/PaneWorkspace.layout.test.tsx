import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { act, create } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationSummary } from '@atlas/backend-adapter';

vi.mock('./SidePane', () => ({ default: ({ conversation }: { conversation: { id: string } }) => `side:${conversation.id}` }));
const { default: PaneWorkspace } = await import('./PaneWorkspace');
const conversation = (id: string) => ({ id, title: id }) as ConversationSummary;
type TestNode = { kind: 'pane'; id: string } | { kind: 'split'; splitId: string; axis: 'row'; ratio: number; first: TestNode; second: TestNode };
const leaf = (id: string): TestNode => ({ kind: 'pane', id });
const split = (splitId: string, first: TestNode, second: TestNode): TestNode => ({ kind: 'split', splitId, axis: 'row', ratio: 0.5, first, second });

afterEach(() => { vi.unstubAllGlobals(); });

describe('PaneWorkspace layout boundaries', () => {
  it('limits a restored layout to four session panes', () => {
    const tree = split('a', leaf('main'), split('b', leaf('side-1'), split('c', leaf('side-2'), split('d', leaf('side-3'), leaf('side-4')))));
    vi.stubGlobal('localStorage', { getItem: () => JSON.stringify(tree), setItem: vi.fn(), removeItem: vi.fn() });
    const markup = renderToStaticMarkup(createElement(PaneWorkspace, {
      besideId: '', activeId: 'main', conversations: ['main', 'side-1', 'side-2', 'side-3', 'side-4'].map(conversation), username: 'Ada', onSwitch: vi.fn(), onRemove: vi.fn(), children: createElement('div', null, 'main'),
    }));
    expect(markup.match(/data-pane-id="side-/g)).toHaveLength(3);
    expect(markup).not.toContain('data-pane-id="side-4"');
    expect(markup.match(/aria-label="关闭分屏"/g)).toHaveLength(3);
  });

  it('keeps other panes and shows a blank draft in the persisted main slot', () => {
    const tree = split('saved', leaf('old-main'), leaf('old-side'));
    vi.stubGlobal('localStorage', { getItem: () => JSON.stringify(tree), setItem: vi.fn(), removeItem: vi.fn() });
    const markup = renderToStaticMarkup(createElement(PaneWorkspace, {
      besideId: '', activeId: '', conversations: [conversation('old-main'), conversation('old-side')], username: 'Ada', onSwitch: vi.fn(), onRemove: vi.fn(), children: createElement('div', { id: 'draft' }, 'draft'),
    }));
    expect(markup).toContain('id="draft"');
    expect(markup).toContain('side:old-side');
    expect(markup).not.toContain('data-pane-id="old-main"');
    expect(markup.match(/aria-label="调整分屏比例"/g)).toHaveLength(1);
  });

  it('promotes the draft to the real conversation in place on its first send', async () => {
    let saved = JSON.stringify(split('saved', leaf('old-main'), leaf('old-side')));
    vi.stubGlobal('localStorage', { getItem: () => saved, setItem: (_key: string, value: string) => { saved = value; }, removeItem: vi.fn() });
    vi.stubGlobal('window', new EventTarget());
    let view!: ReturnType<typeof create>;
    const props = { besideId: '', username: 'Ada', onSwitch: vi.fn(), onRemove: vi.fn(), children: createElement('div', { id: 'main' }, 'main conversation') };
    await act(async () => { view = create(<PaneWorkspace {...props} activeId="" conversations={[conversation('old-main'), conversation('old-side')]} />); });
    expect(view.root.findByProps({ id: 'main' }).children).toEqual(['main conversation']);
    expect(view.root.findByProps({ 'data-pane-id': 'old-side' })).toBeTruthy();
    await act(async () => { view.update(<PaneWorkspace {...props} activeId="new-id" conversations={[conversation('old-main'), conversation('old-side'), conversation('new-id')]} />); });
    expect(view.root.findByProps({ id: 'main' }).children).toEqual(['main conversation']);
    expect(view.root.findByProps({ 'data-pane-id': 'old-side' })).toBeTruthy();
    expect(view.root.findAllByProps({ 'data-pane-id': 'old-main' })).toHaveLength(0);
    const stored = JSON.parse(saved);
    expect(stored.first).toEqual({ kind: 'pane', id: 'new-id' });
    expect(stored.second).toEqual({ kind: 'pane', id: 'old-side' });
    expect(JSON.stringify(stored)).not.toContain('__atlas_draft__');
    act(() => view.unmount());
  });

  it('counts the draft as one of four panes when restoring a busy layout', () => {
    const tree = split('a', leaf('old-main'), split('b', leaf('side-1'), split('c', leaf('side-2'), leaf('side-3'))));
    vi.stubGlobal('localStorage', { getItem: () => JSON.stringify(tree), setItem: vi.fn(), removeItem: vi.fn() });
    const markup = renderToStaticMarkup(createElement(PaneWorkspace, {
      besideId: '', activeId: '', conversations: ['old-main', 'side-1', 'side-2', 'side-3'].map(conversation), username: 'Ada', onSwitch: vi.fn(), onRemove: vi.fn(), children: createElement('div', { id: 'draft' }, 'draft'),
    }));
    expect(markup.match(/data-pane-id="side-/g)).toHaveLength(3);
    expect(markup).not.toContain('data-pane-id="side-4"');
  });

  it('does not restore or persist the local layout in remote read-only mode', async () => {
    const setItem = vi.fn();
    vi.stubGlobal('localStorage', { getItem: () => JSON.stringify(split('saved', leaf('main'), leaf('side'))), setItem, removeItem: vi.fn() });
    vi.stubGlobal('window', new EventTarget());
    let view!: ReturnType<typeof create>;
    await act(async () => { view = create(<PaneWorkspace besideId="" activeId="main" conversations={[conversation('main'), conversation('side')]} username="Ada" onSwitch={vi.fn()} onRemove={vi.fn()} remoteReadOnly><div id="main">main</div></PaneWorkspace>); });
    expect(view.root.findAllByProps({ role: 'separator' })).toHaveLength(0);
    expect(setItem).not.toHaveBeenCalled();
    act(() => view.unmount());
  });
});
