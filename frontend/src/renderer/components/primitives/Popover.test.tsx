// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { Popover, PopoverContent, PopoverTrigger } from './Popover';
import { cleanup, click, mount } from './testUtils';

afterEach(cleanup);

describe('Popover', () => {
  it('opens on trigger click with a labelled dialog and closes on Escape', () => {
    const { container } = mount(<Popover>
      <PopoverTrigger asChild><button type="button">筛选</button></PopoverTrigger>
      <PopoverContent label="筛选条件"><p>只看失败</p></PopoverContent>
    </Popover>);
    click(container.querySelector('button')!);
    const content = document.body.querySelector('[role="dialog"]')!;
    expect(content.getAttribute('aria-label')).toBe('筛选条件');
    expect(content.textContent).toContain('只看失败');
    expect(content.className).toContain('max-h-');
    act(() => {
      (content as HTMLElement).focus();
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
  });

  it('does not render content before the trigger opens it', () => {
    mount(<Popover><PopoverTrigger asChild><button type="button">更多</button></PopoverTrigger>
      <PopoverContent label="更多选项">内容</PopoverContent></Popover>);
    expect(document.body.textContent).not.toContain('内容');
  });
});