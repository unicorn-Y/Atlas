// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ActionCard } from './ActionCard.js';
import { parseActionCard, type ActionCardDispatch, type ActionCardPolicy, type ActionCardProposal } from './index.js';
import { checkActionPayload } from './policy.js';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const card: ActionCardProposal = {
  cardId: 'proposal-1', action: 'workspace.open', title: '打开工作区', brief: '在本地打开此工作区。',
  details: { folder: 'C:/work' }, actions: [{ verb: 'open', label: '打开', payload: { source: 'card' } }],
};
const policy: ActionCardPolicy = {
  actions: {
    'workspace.open': { verbs: ['open'], fields: { source: { type: 'string', required: true, maxLength: 40 } } },
  },
};
const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root });
  act(() => root.render(element));
  return container;
}
function unmountLast(): void {
  const entry = mounted.pop();
  if (!entry) return;
  act(() => entry.root.unmount());
  entry.container.remove();
}
function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
}
afterEach(() => { for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); } });

describe('ActionCard', () => {
  it('routes only the whitelisted verb and schema-valid payload to the host callback', async () => {
    const dispatch = vi.fn(async () => undefined);
    const container = mount(<ActionCard card={card} dispatch={dispatch} policy={policy} />);
    await act(async () => { button(container, '打开').click(); });
    expect(dispatch).toHaveBeenCalledWith({ cardId: 'proposal-1', action: 'workspace.open', verb: 'open', payload: { source: 'card' } });
    expect(container.textContent).toContain('操作已提交');
    expect(button(container, '已执行').hasAttribute('disabled')).toBe(true);
  });

  it('keeps actions disabled with an accessible reason until the host connects them', () => {
    const container = mount(<ActionCard card={card} />);
    const open = button(container, '打开');
    expect(open.hasAttribute('disabled')).toBe(true);
    expect(open.getAttribute('aria-describedby')).toBeTruthy();
    expect(container.textContent).toContain('此卡片尚未连接到可用操作');
  });

  it('rejects a card whose action id is absent from the host whitelist', async () => {
    const dispatch = vi.fn(async () => undefined);
    const foreign: ActionCardProposal = { ...card, action: 'danger.exec', actions: [{ verb: 'run', label: '运行' }] };
    const container = mount(<ActionCard card={foreign} dispatch={dispatch} policy={policy} />);
    const run = button(container, '运行');
    expect(run.hasAttribute('disabled')).toBe(true);
    expect(container.textContent).toContain('不在受信任列表中');
    await act(async () => { run.click(); });
    expect(dispatch).not.toHaveBeenCalled();
  });

  it('rejects undeclared verbs even when the action id is trusted', async () => {
    const dispatch = vi.fn(async () => undefined);
    const extended: ActionCardProposal = {
      ...card,
      actions: [
        { verb: 'open', label: '打开', payload: { source: 'card' } },
        { verb: 'delete', label: '删除', payload: { source: 'card' } },
      ],
    };
    const container = mount(<ActionCard card={extended} dispatch={dispatch} policy={policy} />);
    const remove = button(container, '删除');
    expect(remove.hasAttribute('disabled')).toBe(true);
    expect(container.textContent).toContain('未授权的操作：delete');
    await act(async () => { remove.click(); });
    expect(dispatch).not.toHaveBeenCalled();
  });

  it('rejects undeclared, missing and mistyped payload fields before dispatch', async () => {
    const dispatch = vi.fn(async () => undefined);
    expect(checkActionPayload(policy, card, 'open', { source: 'card' })).toEqual({ ok: true });
    expect(checkActionPayload(policy, card, 'open', { source: 'card', extra: 'x' }).ok).toBe(false);
    expect(checkActionPayload(policy, card, 'open', {}).ok).toBe(false);
    expect(checkActionPayload(policy, card, 'open', { source: 'x'.repeat(41) }).ok).toBe(false);

    const extra: ActionCardProposal = { ...card, actions: [{ verb: 'open', label: '打开', payload: { source: 'card', extra: 'x' } }] };
    const container = mount(<ActionCard card={extra} dispatch={dispatch} policy={policy} />);
    const open = button(container, '打开');
    expect(open.hasAttribute('disabled')).toBe(true);
    expect(container.textContent).toContain('未声明的参数：extra');
    await act(async () => { open.click(); });
    expect(dispatch).not.toHaveBeenCalled();
  });

  it('requires a second confirmation and dispatches exactly once', async () => {
    const dispatch = vi.fn(async () => undefined);
    const confirming: ActionCardPolicy = {
      actions: { 'workspace.open': { verbs: ['open'], confirm: ['open'], fields: { source: { type: 'string', required: true } } } },
    };
    const container = mount(<ActionCard card={card} dispatch={dispatch} policy={confirming} />);
    await act(async () => { button(container, '打开').click(); });
    expect(dispatch).not.toHaveBeenCalled();
    expect(container.textContent).toContain('确认执行“打开”');

    await act(async () => { button(container, '取消').click(); });
    expect(dispatch).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain('确认执行“打开”');

    await act(async () => { button(container, '打开').click(); });
    await act(async () => {
      const confirm = button(container, '确认执行');
      confirm.click();
      confirm.click();
    });
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(button(container, '已执行').hasAttribute('disabled')).toBe(true);
    await act(async () => { button(container, '已执行').click(); });
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it('prevents duplicate dispatch on rapid double click of a non-confirming action', async () => {
    let release!: () => void;
    const dispatch = vi.fn(() => new Promise<void>(resolve => { release = resolve; }));
    const container = mount(<ActionCard card={card} dispatch={dispatch} policy={policy} />);
    await act(async () => {
      const open = button(container, '打开');
      open.click();
      open.click();
    });
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('正在执行…');
    await act(async () => { release(); await Promise.resolve(); });
    expect(container.textContent).toContain('操作已提交');
  });

  it('shows a failure and never retries automatically', async () => {
    const dispatch = vi.fn(async () => { throw new Error('网络断开'); });
    const container = mount(<ActionCard card={card} dispatch={dispatch} policy={policy} />);
    await act(async () => { button(container, '打开').click(); });
    expect(container.textContent).toContain('执行失败：网络断开');
    expect(button(container, '已执行').hasAttribute('disabled')).toBe(true);
    await act(async () => { button(container, '已执行').click(); });
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it('ignores a dispatch result after unmount', async () => {
    let release!: () => void;
    const dispatch: ActionCardDispatch = vi.fn(() => new Promise<void>(resolve => { release = resolve; }));
    const container = mount(<ActionCard card={card} dispatch={dispatch} policy={policy} />);
    act(() => { button(container, '打开').click(); });
    unmountLast();
    await act(async () => { release(); await Promise.resolve(); });
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe('');
  });

  it('rejects unsafe or oversized contracts and renders ordinary text as text', () => {
    expect(parseActionCard({ ...card, cardId: '../bad' })).toBeNull();
    expect(parseActionCard({ ...card, actions: [{ verb: 'open', label: 'open' }], details: { script: '<script>alert(1)</script>' } })?.details.script)
      .toBe('<script>alert(1)</script>');
    expect(parseActionCard({ ...card, brief: 'x'.repeat(5000) })?.brief).toHaveLength(4000);
  });
});