// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { ShortcutKeys } from './ShortcutKeys';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('ShortcutKeys', () => {
  it('renders one keycap per key and treats + as a separator, with a spoken combination', () => {
    const { container } = mount(<ShortcutKeys keys={['Ctrl', '+', 'Shift', 'K']} variant="tooltip" />);
    const keys = [...container.querySelectorAll('kbd')].map((node) => node.textContent);
    expect(keys).toEqual(['Ctrl', 'Shift', 'K']);
    expect(container.textContent).toBe('Ctrl+ShiftK');
    expect(container.firstElementChild!.getAttribute('aria-label')).toBe('Ctrl + Shift K');
    expect(container.querySelector('[data-separator]')?.textContent).toBe('+');
  });

  it('accepts a single key', () => {
    const { container } = mount(<ShortcutKeys keys={['Esc']} />);
    expect(container.querySelectorAll('kbd')).toHaveLength(1);
  });
});