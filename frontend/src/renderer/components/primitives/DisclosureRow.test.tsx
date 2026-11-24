// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { DisclosureRow } from './DisclosureRow';
import { cleanup, click, mount, press } from './testUtils';

afterEach(cleanup);

function Harness({ rowClick = false, expandable = true }: { rowClick?: boolean; expandable?: boolean }) {
  const [open, setOpen] = useState(false);
  return <DisclosureRow title="工具调用" open={open} onToggle={() => setOpen((value) => !value)}
    expandable={expandable} expandOnRowClick={rowClick} collapsedContent={<span>3 步</span>}>
    <p>展开后的详情</p>
  </DisclosureRow>;
}

describe('DisclosureRow', () => {
  it('toggles from the leading button and only mounts content while open', () => {
    const { container } = mount(<Harness />);
    const toggle = container.querySelector('button')!;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(container.textContent).toContain('3 步');
    expect(container.textContent).not.toContain('展开后的详情');
    click(toggle);
    expect(container.querySelector('button')!.getAttribute('aria-expanded')).toBe('true');
    expect(container.textContent).toContain('展开后的详情');
  });

  it('supports a whole-row disclosure target with Enter and Space', () => {
    const { container, root } = mount(<Harness rowClick />);
    const row = container.querySelector('[role="button"]')!;
    expect(row.getAttribute('aria-expanded')).toBe('false');
    press(row, 'Enter');
    expect(container.querySelector('[role="button"]')!.getAttribute('aria-expanded')).toBe('true');
    press(container.querySelector('[role="button"]')!, ' ');
    expect(container.querySelector('[role="button"]')!.getAttribute('aria-expanded')).toBe('false');
    root.unmount();
  });

  it('keeps the header a static row when it is not expandable', () => {
    const { container } = mount(<Harness expandable={false} />);
    expect(container.querySelector('button')).toBeNull();
    expect(container.querySelector('[role="button"]')).toBeNull();
  });
});