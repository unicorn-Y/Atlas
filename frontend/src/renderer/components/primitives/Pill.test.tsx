// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Pill } from './Pill';
import { cleanup, click, mount } from './testUtils';

afterEach(cleanup);

describe('Pill', () => {
  it('is a static span without a click handler', () => {
    const { container } = mount(<Pill active>已完成</Pill>);
    const node = container.firstElementChild!;
    expect(node.tagName).toBe('SPAN');
    expect(node.getAttribute('aria-current')).toBe('true');
  });

  it('becomes a pressed button when interactive', () => {
    const onClick = vi.fn();
    const { container } = mount(<Pill active onClick={onClick}>运行中</Pill>);
    const button = container.querySelector('button')!;
    expect(button.getAttribute('aria-pressed')).toBe('true');
    expect(button.className).toContain('focus-visible:ring-2');
    click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});