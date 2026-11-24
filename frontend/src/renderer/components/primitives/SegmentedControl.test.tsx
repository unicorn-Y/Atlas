// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { SegmentedControl } from './SegmentedControl';
import { cleanup, click, mount, press } from './testUtils';

afterEach(cleanup);

const OPTIONS = [
  { value: 'chat', label: '对话' },
  { value: 'trajectory', label: '轨迹' },
  { value: 'stats', label: '统计', disabled: true },
  { value: 'goals', label: '目标' },
] as const;

type Value = typeof OPTIONS[number]['value'];

function Harness({ disabled = false }: { disabled?: boolean }) {
  const [value, setValue] = useState<Value>('chat');
  return <SegmentedControl id="view" value={value} options={OPTIONS} onChange={setValue} label="会话视图" disabled={disabled} />;
}

describe('SegmentedControl', () => {
  it('renders a labelled tablist with exactly one tab stop and aria-controls targets', () => {
    const { container } = mount(<Harness />);
    const list = container.querySelector('[role="tablist"]')!;
    expect(list.getAttribute('aria-label')).toBe('会话视图');
    const tabs = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    expect(tabs.map((tab) => tab.getAttribute('aria-selected'))).toEqual(['true', 'false', 'false', 'false']);
    expect(tabs.map((tab) => tab.tabIndex)).toEqual([0, -1, -1, -1]);
    expect(tabs[0]!.id).toBe('view-chat');
    expect(tabs[0]!.getAttribute('aria-controls')).toBe('view-chat-panel');
  });

  it('wraps with ArrowRight and skips disabled segments', () => {
    const { container } = mount(<Harness />);
    press(container.querySelector('[role="tab"][aria-selected="true"]')!, 'ArrowRight');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('轨迹');
    press(container.querySelector('[role="tab"][aria-selected="true"]')!, 'ArrowRight');
    // stats is disabled, so goals is the next enabled segment.
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('目标');
    press(container.querySelector('[role="tab"][aria-selected="true"]')!, 'ArrowRight');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('对话');
  });

  it('supports Home/End, clicks, and a globally locked control', () => {
    const { container } = mount(<Harness />);
    press(container.querySelector('[role="tab"]')!, 'End');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('目标');
    press(container.querySelector('[role="tab"][aria-selected="true"]')!, 'Home');
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('对话');
    click([...container.querySelectorAll('[role="tab"]')][1]!);
    expect(container.querySelector('[role="tab"][aria-selected="true"]')!.textContent).toBe('轨迹');
    cleanup();

    const locked = mount(<Harness disabled />);
    const buttons = [...locked.container.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    expect(buttons.every((button) => button.disabled)).toBe(true);
    expect(locked.container.querySelector('[role="tablist"]')!.getAttribute('aria-disabled')).toBe('true');
  });
});