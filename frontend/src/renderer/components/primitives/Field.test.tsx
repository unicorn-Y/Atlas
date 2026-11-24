// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { Field, fieldDescribedBy, fieldInvalid } from './Field';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('Field a11y contract', () => {
  it('joins hint and error ids in order and omits the absent one', () => {
    expect(fieldDescribedBy('title', { hint: '不超过 80 字', error: '必填' })).toBe('title-hint title-error');
    expect(fieldDescribedBy('title', { hint: '不超过 80 字' })).toBe('title-hint');
    expect(fieldDescribedBy('title', { error: '必填' })).toBe('title-error');
    expect(fieldDescribedBy('title', {})).toBeUndefined();
    expect(fieldInvalid('')).toBeUndefined();
    expect(fieldInvalid('boom')).toBe(true);
  });

  it('renders a visible label, a required marker and an alert for errors', () => {
    const { container } = mount(<Field htmlFor="note" label="补充说明" hint="最多 2000 字" error="内容太长" required>
      <textarea id="note" aria-invalid aria-describedby={fieldDescribedBy('note', { hint: true, error: true })} />
    </Field>);
    expect(container.querySelector('label')!.htmlFor).toBe('note');
    expect(container.querySelector('label')!.textContent).toContain('*');
    expect(container.querySelector('label')!.textContent).toContain('（必填）');
    const alert = container.querySelector('[role="alert"]')!;
    expect(alert.textContent).toBe('内容太长');
    // Error replaces the hint line; the input points at the error id.
    expect(container.querySelector('#note-hint')).toBeNull();
    expect(container.querySelector('textarea')!.getAttribute('aria-describedby')).toBe('note-hint note-error');
  });

  it('hides the visible label but keeps it accessible when asked', () => {
    const { container } = mount(<Field htmlFor="q" label="搜索" labelHidden><input id="q" /></Field>);
    expect(container.querySelector('label')!.className).toContain('sr-only');
  });
});