// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { Tag } from './Tag';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('Tag', () => {
  it('renders a read-only badge with the requested tone and value', () => {
    const { container } = mount(<Tag tone="danger" value="failed">失败</Tag>);
    const node = container.firstElementChild!;
    expect(node.tagName).toBe('SPAN');
    expect(node.getAttribute('data-tone')).toBe('danger');
    expect(node.getAttribute('data-value')).toBe('failed');
    expect(node.className).toContain('rounded-full');
    expect(node.querySelector('button')).toBeNull();
  });

  it('defaults to the outline tone', () => {
    const { container } = mount(<Tag>默认</Tag>);
    expect(container.firstElementChild!.getAttribute('data-tone')).toBe('outline');
  });
});