// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { Input, Textarea } from './Input';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('Input', () => {
  it('wraps a native input, keeps a leading icon decorative and forwards invalid state', () => {
    const { container } = mount(<Input aria-label="搜索" icon={<span data-icon>🔍</span>} aria-invalid compact />);
    const input = container.querySelector('input')!;
    expect(input.getAttribute('aria-label')).toBe('搜索');
    expect(input.getAttribute('aria-invalid')).toBe('true');
    expect(container.querySelector('[data-icon]')?.closest('[aria-hidden="true"]')).not.toBeNull();
    expect(container.querySelector('span')?.className).toContain('h-7');
  });

  it('carries the keyboard focus ring class', () => {
    const { container } = mount(<Input aria-label="名称" />);
    expect(container.querySelector('input')!.className).toContain('focus-visible:ring-2');
  });
});

describe('Textarea', () => {
  it('caps its height at the requested row count and stays labelled', () => {
    const { container } = mount(<Textarea aria-label="补充说明" maxRows={4} rows={2} />);
    const area = container.querySelector('textarea')!;
    expect(area.getAttribute('aria-label')).toBe('补充说明');
    expect(area.getAttribute('rows')).toBe('2');
    expect(area.style.maxHeight).toBe(`${4 * 1.55}em`);
  });
});