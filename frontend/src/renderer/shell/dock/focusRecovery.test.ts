// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { observeDockFocus } from './focusRecovery.js';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const disposers: Array<() => void> = [];
afterEach(() => { for (const dispose of disposers.splice(0)) dispose(); document.body.replaceChildren(); });

async function flushMutation(): Promise<void> { await new Promise(resolve => setTimeout(resolve, 0)); }
function dock(): { owner: HTMLElement; replace(): HTMLInputElement } {
  const owner = document.createElement('div'); owner.tabIndex = -1; owner.dataset.atlasDock = '';
  const pane = document.createElement('div'); pane.tabIndex = -1; pane.dataset.dockPane = 'pane-a';
  const tab = document.createElement('div'); tab.dataset.dockOccurrence = 'occurrence-1';
  const input = document.createElement('input'); input.dataset.dockFocusKey = 'filter'; input.value = 'abcdef';
  tab.append(input); pane.append(tab); owner.append(pane); document.body.append(owner);
  const replace = () => {
    const newPane = pane.cloneNode(false) as HTMLElement;
    newPane.dataset.dockPane = 'pane-b';
    const newTab = document.createElement('div'); newTab.dataset.dockOccurrence = 'occurrence-1';
    const next = document.createElement('input'); next.dataset.dockFocusKey = 'filter'; next.value = 'abcdef';
    newTab.append(next); newPane.append(newTab); pane.replaceWith(newPane); return next;
  };
  return { owner, replace };
}

describe('observeDockFocus', () => {
  it('restores focus and selection to the same occurrence moved into another pane', async () => {
    const { owner, replace } = dock();
    disposers.push(observeDockFocus(owner));
    const input = owner.querySelector('input')!;
    input.focus(); input.setSelectionRange(2, 5);
    const next = replace();
    await flushMutation();
    expect(document.activeElement).toBe(next);
    expect(next.selectionStart).toBe(2);
    expect(next.selectionEnd).toBe(5);
    expect(next.closest<HTMLElement>('[data-dock-pane]')?.dataset.dockPane).toBe('pane-b');
  });

  it('does not steal focus after the user moves outside the dock', async () => {
    const { owner, replace } = dock();
    disposers.push(observeDockFocus(owner));
    owner.querySelector('input')!.focus();
    const outside = document.createElement('button'); document.body.append(outside); outside.focus();
    replace();
    await flushMutation();
    expect(document.activeElement).toBe(outside);
  });

  it('falls back to the surviving pane when the focused occurrence closes', async () => {
    const { owner } = dock();
    disposers.push(observeDockFocus(owner));
    owner.querySelector('input')!.focus();
    owner.querySelector('[data-dock-occurrence]')!.remove();
    await flushMutation();
    expect(document.activeElement).toBe(owner.querySelector('[data-dock-pane]'));
  });
});
