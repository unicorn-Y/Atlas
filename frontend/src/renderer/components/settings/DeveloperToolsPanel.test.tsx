// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DeveloperToolsPanel, { DEVELOPER_TOOLS_PREF } from './DeveloperToolsPanel';
import { cleanup, click, mount } from '../primitives/testUtils';

function buttonByText(container: HTMLElement, text: string): HTMLButtonElement | undefined {
  return Array.from(container.querySelectorAll('button')).find((item) => item.textContent?.includes(text));
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
});

describe('DeveloperToolsPanel', () => {
  it('starts hidden and keeps the preference off by default', () => {
    const { container } = mount(<DeveloperToolsPanel />);

    const control = container.querySelector('[role="switch"]')!;
    expect(control.getAttribute('aria-checked')).toBe('false');
    expect(container.querySelector('[data-developer-tools="off"]')).not.toBeNull();
    expect(buttonByText(container, '打开 DevTools')).toBeUndefined();
    expect(localStorage.getItem(DEVELOPER_TOOLS_PREF)).toBeNull();
  });

  it('persists the switch, broadcasts the change and reveals the actions', () => {
    const { container } = mount(<DeveloperToolsPanel />);
    const changed = vi.fn();
    window.addEventListener('atlas:developer-tools-changed', changed, { once: true });

    click(container.querySelector('[role="switch"]')!);

    expect(container.querySelector('[role="switch"]')!.getAttribute('aria-checked')).toBe('true');
    expect(localStorage.getItem(DEVELOPER_TOOLS_PREF)).toBe('true');
    expect(changed).toHaveBeenCalledTimes(1);
    expect(buttonByText(container, '打开 DevTools')).toBeDefined();
    expect(buttonByText(container, '采集堆快照')).toBeDefined();
  });

  it('opens DevTools through the desktop bridge and reports the result', async () => {
    localStorage.setItem(DEVELOPER_TOOLS_PREF, 'true');
    const openDevTools = vi.fn().mockResolvedValue(true);
    (window as unknown as { atlasDesktop?: { openDevTools: typeof openDevTools } }).atlasDesktop = { openDevTools };
    const { container } = mount(<DeveloperToolsPanel />);

    await act(async () => { click(buttonByText(container, '打开 DevTools')!); });

    expect(openDevTools).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('已打开开发者工具');
  });

  it('disables bridge-only actions when the renderer runs in a browser', () => {
    localStorage.setItem(DEVELOPER_TOOLS_PREF, 'true');
    const { container } = mount(<DeveloperToolsPanel />);

    expect(buttonByText(container, '打开 DevTools')!.disabled).toBe(true);
    expect(buttonByText(container, '采集堆快照')!.disabled).toBe(true);
    // The debug overlay toggle is a window event and stays available.
    expect(buttonByText(container, '切换实时调试浮层')!.disabled).toBe(false);
  });
});