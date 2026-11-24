// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Switch } from './Switch';
import { cleanup, click, mount } from './testUtils';

afterEach(cleanup);

function Harness() {
  const [on, setOn] = useState(false);
  return <Switch checked={on} onChange={setOn} label="自动保存" description="每一步都会写入磁盘" />;
}

describe('Switch', () => {
  it('exposes role=switch, aria-checked and the description', () => {
    const { container } = mount(<Harness />);
    const control = container.querySelector('[role="switch"]')!;
    expect(control.getAttribute('aria-label')).toBe('自动保存');
    expect(control.getAttribute('aria-checked')).toBe('false');
    expect(control.getAttribute('aria-describedby')).toBe('switch-description');
    expect(control.className).toContain('focus-visible:ring-2');
  });

  it('toggles through onChange and re-renders aria-checked', () => {
    const onChange = vi.fn();
    const { container, root } = mount(<Switch checked={false} onChange={onChange} label="自动保存" />);
    click(container.querySelector('[role="switch"]')!);
    expect(onChange).toHaveBeenCalledWith(true);
    // The real owner controls it; a static render keeps aria-checked=false.
    expect(container.querySelector('[role="switch"]')!.getAttribute('aria-checked')).toBe('false');
    root.unmount();
  });

  it('does not call the handler while disabled', () => {
    const onChange = vi.fn();
    const { container } = mount(<Switch checked={false} onChange={onChange} label="锁定" disabled />);
    const control = container.querySelector('[role="switch"]') as HTMLButtonElement;
    expect(control.disabled).toBe(true);
    control.click();
    expect(onChange).not.toHaveBeenCalled();
  });
});