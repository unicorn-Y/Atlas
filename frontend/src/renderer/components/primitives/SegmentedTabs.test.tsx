// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { SegmentedTabs, type SegmentedTab } from './SegmentedTabs';
import { cleanup, click, mount, press } from './testUtils';

afterEach(cleanup);

type View = 'chat' | 'trajectory' | 'locked';
const ITEMS: readonly [SegmentedTab<View>, ...SegmentedTab<View>[]] = [
  { value: 'chat', label: '对话', id: 'tab-chat', panelId: 'panel-chat' },
  { value: 'trajectory', label: '轨迹', id: 'tab-trajectory', panelId: 'panel-trajectory' },
  { value: 'locked', label: '锁定', id: 'tab-locked', panelId: 'panel-locked', disabled: true },
];

function Harness() {
  const [value, setValue] = useState<View>('chat');
  return <SegmentedTabs items={ITEMS} value={value} onChange={setValue} label="会话视图" />;
}

describe('SegmentedTabs', () => {
  it('keeps one tab stop and links each tab to its panel', () => {
    const { container } = mount(<Harness />);
    const tabs = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    expect(tabs.map((tab) => tab.tabIndex)).toEqual([0, -1, -1]);
    expect(tabs[0]!.getAttribute('aria-controls')).toBe('panel-chat');
    expect(container.querySelector('[role="tablist"]')!.getAttribute('aria-label')).toBe('会话视图');
  });

  it('moves focus and selection with ArrowLeft/Right, wrapping and skipping disabled', () => {
    const { container } = mount(<Harness />);
    const first = container.querySelector<HTMLButtonElement>('[role="tab"]')!;
    first.focus();
    press(first, 'ArrowRight');
    expect(document.activeElement?.textContent).toBe('轨迹');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('轨迹');
    press(document.activeElement!, 'ArrowRight');
    // locked is disabled: wrap back to the first tab.
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('对话');
    press(document.activeElement!, 'ArrowLeft');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('轨迹');
  });

  it('selects by click and ignores a disabled tab', () => {
    const { container } = mount(<Harness />);
    click([...container.querySelectorAll('[role="tab"]')][2]!);
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('对话');
    click([...container.querySelectorAll('[role="tab"]')][1]!);
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('轨迹');
  });
});