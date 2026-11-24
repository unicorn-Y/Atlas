// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import KeymapDialog from './KeymapDialog';
import { cleanup, mount, press } from './primitives/testUtils';

afterEach(() => { cleanup(); });

describe('KeymapDialog', () => {
  it('closes on Escape without letting the global shortcut handler see the key', () => {
    const onClose = vi.fn();
    const globalHandler = vi.fn();
    document.addEventListener('keydown', globalHandler);
    try {
      const { container } = mount(<KeymapDialog onClose={onClose} />);
      const dialog = container.querySelector('[role="dialog"]');
      expect(dialog).not.toBeNull();
      press(dialog as Element, 'Escape');
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(globalHandler).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener('keydown', globalHandler);
    }
  });

  it('ignores other keys', () => {
    const onClose = vi.fn();
    const { container } = mount(<KeymapDialog onClose={onClose} />);
    press(container.querySelector('[role="dialog"]') as Element, 'Enter');
    expect(onClose).not.toHaveBeenCalled();
  });
});