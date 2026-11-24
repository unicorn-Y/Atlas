// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Checkbox } from './Checkbox';
import { cleanup, click, mount } from './testUtils';

afterEach(cleanup);

function Harness({ initial = false, disabled = false, indeterminate = false }: {
  initial?: boolean; disabled?: boolean; indeterminate?: boolean;
}) {
  const [checked, setChecked] = useState(initial);
  return <Checkbox checked={checked} onChange={setChecked} label="启用跟踪"
    description="会记录每次工具调用" disabled={disabled} indeterminate={indeterminate} />;
}

describe('Checkbox', () => {
  it('associates its label, description and native checkbox role', () => {
    const { container } = mount(<Harness />);
    const input = container.querySelector('input[type="checkbox"]')!;
    const label = container.querySelector('label')!;
    expect(label.htmlFor).toBe(input.id);
    expect(input.getAttribute('aria-describedby')).toBe(`${input.id}-description`);
    expect(container.textContent).toContain('会记录每次工具调用');
  });

  it('reports the requested state on click and stays controlled', () => {
    const onChange = vi.fn();
    const { container } = mount(<Checkbox checked={false} onChange={onChange} label="同意" />);
    click(container.querySelector('input')!);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it('reflects indeterminate and refuses input when disabled', () => {
    const { container } = mount(<Harness indeterminate disabled />);
    const input = container.querySelector('input')! as HTMLInputElement & { indeterminate: boolean };
    expect(input.indeterminate).toBe(true);
    expect(input.disabled).toBe(true);
    expect(input.className).toContain('focus-visible:ring-2');
  });
});