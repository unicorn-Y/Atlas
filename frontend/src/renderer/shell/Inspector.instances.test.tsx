// @vitest-environment happy-dom
import { act } from 'react';
import type { ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Inspector, { moveInspectorInstanceBefore } from './Inspector';
import { cleanup, mount } from '../components/primitives/testUtils';

const noop = vi.fn();

function inspectorProps(tab: string): ComponentProps<typeof Inspector> {
  return {
    tab, onTab: noop, onClose: noop, canvasEvents: [], artifacts: [], modelName: 'test',
    tools: [], skills: [], activeSkills: [], capabilities: [], apiBaseUrl: 'http://127.0.0.1:8876', connected: false,
    onToast: noop, workspace: 'D:/Atlas', onChooseWorkspace: noop, browserUrl: '', onBrowserUrl: noop,
    browserSuggestions: [], onPick: noop, terminalCommand: null, onSendToAtlas: noop, onPreview: noop,
    conversationId: 'session-instances', worktree: null, onWorktreeChanged: noop, onAsk: noop, username: 'Ada',
  };
}

const tabLabels = (container: HTMLElement) => [...container.querySelectorAll('[data-inspector-instance] [role="tab"]')]
  .map((node) => node.getAttribute('aria-label'));

const rerender = (root: ReturnType<typeof mount>['root'], patch: Partial<ComponentProps<typeof Inspector>>) => {
  act(() => root.render(<Inspector {...inspectorProps('files')} {...patch} />));
};

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('Inspector tab instances', () => {
  it('keeps separate file instances and preserves their internal panel state', () => {
    const { container, root } = mount(<Inspector {...inspectorProps('files')} previewPath="src/a.ts" />);
    expect(tabLabels(container)).toContain('a.ts');
    rerender(root, { previewPath: 'src/b.ts' });
    expect(tabLabels(container)).toContain('a.ts');
    expect(tabLabels(container)).toContain('b.ts');
    const panels = [...container.querySelectorAll('[data-inspector-instance-panel]')].map((node) => node.getAttribute('data-inspector-instance-panel'));
    expect(panels.some((id) => id?.includes('a.ts'))).toBe(true);
    expect(panels.some((id) => id?.includes('b.ts'))).toBe(true);
    // Switching instances hides, rather than unmounts, the other file panel.
    const aTab = [...container.querySelectorAll('[data-inspector-instance]')].find((node) => node.textContent?.includes('a.ts'))!;
    const aButton = aTab.querySelector('[role="tab"]') as HTMLButtonElement;
    act(() => aButton.click());
    const aPanel = [...container.querySelectorAll('[data-inspector-instance-panel]')].find((node) => node.getAttribute('data-inspector-instance-panel')?.includes('a.ts'))! as HTMLElement;
    const bPanel = [...container.querySelectorAll('[data-inspector-instance-panel]')].find((node) => node.getAttribute('data-inspector-instance-panel')?.includes('b.ts'))! as HTMLElement;
    expect(aPanel.hidden).toBe(false);
    expect(bPanel.hidden).toBe(true);
  });

  it('middle-click closes the instance without activating it', () => {
    const { container, root } = mount(<Inspector {...inspectorProps('files')} previewPath="src/a.ts" />);
    rerender(root, { previewPath: 'src/b.ts' });
    const aInstance = [...container.querySelectorAll('[data-inspector-instance]')].find((node) => node.textContent?.includes('a.ts'))!;
    const bInstance = [...container.querySelectorAll('[data-inspector-instance]')].find((node) => node.textContent?.includes('b.ts'))!;
    const bButton = bInstance.querySelector('[role="tab"]') as HTMLButtonElement;
    expect(bButton.getAttribute('aria-selected')).toBe('true');
    act(() => {
      bButton.dispatchEvent(new MouseEvent('auxclick', { button: 1, bubbles: true, cancelable: true }));
    });
    expect(tabLabels(container)).toContain('a.ts');
    expect(tabLabels(container)).not.toContain('b.ts');
    const aButton = aInstance.querySelector('[role="tab"]') as HTMLButtonElement;
    expect(aButton.getAttribute('aria-selected')).toBe('true');
  });

  it('reorders instances by drag and moves the focus with keyboard navigation', () => {
    const { container, root } = mount(<Inspector {...inspectorProps('files')} previewPath="src/a.ts" />);
    rerender(root, { previewPath: 'src/b.ts' });
    expect(moveInspectorInstanceBefore(['x', 'y', 'z'], 'z', 'x')).toEqual(['z', 'x', 'y']);
    const aInstance = [...container.querySelectorAll('[data-inspector-instance]')].find((node) => node.textContent?.includes('a.ts'))!;
    const bInstance = [...container.querySelectorAll('[data-inspector-instance]')].find((node) => node.textContent?.includes('b.ts'))!;
    const dataTransfer = {
      data: {} as Record<string, string>,
      setData(type: string, value: string) { this.data[type] = value; },
      getData(type: string) { return this.data[type] ?? ''; },
      effectAllowed: 'move',
    };
    act(() => {
      const event = new Event('dragstart', { bubbles: true, cancelable: true });
      Object.defineProperty(event, 'dataTransfer', { value: dataTransfer });
      bInstance.dispatchEvent(event);
      const drop = new Event('drop', { bubbles: true, cancelable: true });
      Object.defineProperty(drop, 'dataTransfer', { value: dataTransfer });
      aInstance.dispatchEvent(drop);
    });
    const order = tabLabels(container);
    expect(order.indexOf('b.ts')).toBeLessThan(order.indexOf('a.ts'));
    const bButton = bInstance.querySelector('[role="tab"]') as HTMLButtonElement;
    act(() => {
      bButton.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }));
    });
    // Focus follows the instance to its neighbour, not back to a tab-kind default.
    expect((container.querySelector('[data-inspector-instance] [role="tab"][aria-selected="true"]') as HTMLElement).getAttribute('aria-label')).toBe('a.ts');
  });
});
