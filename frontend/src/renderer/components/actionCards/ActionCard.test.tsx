// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ActionCard } from './ActionCard.js';
import { parseActionCard, type ActionCardProposal } from './contracts.js';

const card: ActionCardProposal = {
  cardId: 'proposal-1', action: 'workspace.open', title: '打开工作区', brief: '在本地打开此工作区。',
  details: { folder: 'C:/work' }, actions: [{ verb: 'open', label: '打开', payload: { source: 'card' } }],
};
const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root });
  act(() => root.render(element));
  return container;
}
afterEach(() => { for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); } });

describe('ActionCard', () => {
  it('routes only the selected verb and payload to the supplied host callback', async () => {
    const dispatch = vi.fn(async () => undefined);
    const container = mount(<ActionCard card={card} dispatch={dispatch} />);
    await act(async () => { (container.querySelector('button') as HTMLButtonElement).click(); });
    expect(dispatch).toHaveBeenCalledWith({ cardId: 'proposal-1', action: 'workspace.open', verb: 'open', payload: { source: 'card' } });
    expect(container.textContent).toContain('操作已提交');
  });

  it('keeps actions disabled with an accessible reason until the host connects them', () => {
    const container = mount(<ActionCard card={card} />);
    const button = container.querySelector('button')!;
    expect(button.hasAttribute('disabled')).toBe(true);
    expect(button.getAttribute('aria-describedby')).toBeTruthy();
    expect(container.textContent).toContain('此卡片尚未连接到可用操作');
  });

  it('rejects unsafe or oversized contracts and renders ordinary text as text', () => {
    expect(parseActionCard({ ...card, cardId: '../bad' })).toBeNull();
    expect(parseActionCard({ ...card, actions: [{ verb: 'open', label: 'open' }], details: { script: '<script>alert(1)</script>' } })?.details.script)
      .toBe('<script>alert(1)</script>');
    expect(parseActionCard({ ...card, brief: 'x'.repeat(5000) })?.brief).toHaveLength(4000);
  });
});
