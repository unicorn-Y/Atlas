// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { InlineEditor } from './InlineEditor';
import { cleanup, mount, press } from './testUtils';

afterEach(cleanup);

function Harness({ onSave = vi.fn(), onCancel = vi.fn() }: { onSave?: () => void; onCancel?: () => void }) {
  const [value, setValue] = useState('草稿');
  return <InlineEditor value={value} onChange={setValue} onSave={onSave} onCancel={onCancel} label="排队消息" hint="Enter 保存" />;
}

describe('InlineEditor', () => {
  it('saves on Enter and inserts a newline on Shift+Enter', () => {
    const onSave = vi.fn();
    const { container } = mount(<Harness onSave={onSave} />);
    const area = container.querySelector('textarea')!;
    expect(area.getAttribute('aria-label')).toBe('排队消息');
    expect(container.textContent).toContain('Enter 保存');
    press(area, 'Enter', { shiftKey: true });
    expect(onSave).not.toHaveBeenCalled();
    press(area, 'Enter');
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it('cancels on Escape and ignores Enter during IME composition', () => {
    const onSave = vi.fn();
    const onCancel = vi.fn();
    const { container } = mount(<Harness onSave={onSave} onCancel={onCancel} />);
    const area = container.querySelector('textarea')!;
    press(area, 'Enter', { isComposing: true });
    expect(onSave).not.toHaveBeenCalled();
    press(area, 'Escape');
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('edits through onChange', () => {
    let value = '旧';
    const onChange = vi.fn((next: string) => { value = next; });
    const { container } = mount(<InlineEditor value={value} onChange={onChange} onSave={() => undefined} onCancel={() => undefined} label="名称" />);
    const area = container.querySelector('textarea')!;
    const setValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
    setValue?.call(area, '新');
    area.dispatchEvent(new Event('input', { bubbles: true }));
    // React's synthetic input event reads value from the node.
    expect(onChange).toHaveBeenCalledWith('新');
  });
});