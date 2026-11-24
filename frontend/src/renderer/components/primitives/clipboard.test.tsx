// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fileSizeText, useClipboardCopy, writeClipboard } from './clipboard';
import { cleanup, mount } from './testUtils';

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

function installClipboard(writeText: (text: string) => Promise<void>): void {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
}

describe('fileSizeText', () => {
  it('formats bytes, kilobytes, megabytes and rejects nonsense', () => {
    expect(fileSizeText(0)).toBe('0 B');
    expect(fileSizeText(512)).toBe('512 B');
    expect(fileSizeText(1536)).toBe('1.5 KB');
    expect(fileSizeText(10 * 1024 * 1024)).toBe('10 MB');
    expect(fileSizeText(Number.NaN)).toBe('—');
    expect(fileSizeText(-1)).toBe('—');
  });
});

describe('writeClipboard', () => {
  it('uses the async clipboard API when available', async () => {
    const writeText = vi.fn(async () => undefined);
    installClipboard(writeText);
    await expect(writeClipboard('hello')).resolves.toBe(true);
    expect(writeText).toHaveBeenCalledWith('hello');
  });

  it('falls back to a temporary textarea when the async API rejects', async () => {
    installClipboard(vi.fn(async () => { throw new Error('denied'); }));
    const exec = vi.fn(() => true);
    Object.defineProperty(document, 'execCommand', { configurable: true, value: exec });
    await expect(writeClipboard('fallback')).resolves.toBe(true);
    expect(exec).toHaveBeenCalledWith('copy');
    expect(document.body.querySelector('textarea[readonly]')).toBeNull();
  });
});

describe('useClipboardCopy', () => {
  it('reports copied and resets to idle after the timeout', async () => {
    vi.useFakeTimers();
    installClipboard(vi.fn(async () => undefined));
    let state = 'idle';
    function Probe() {
      const copy = useClipboardCopy(100);
      state = copy.state;
      return <button type="button" onClick={() => void copy.copy('x')}>复制</button>;
    }
    const { container } = mount(<Probe />);
    await act(async () => {
      container.querySelector('button')!.click();
      await Promise.resolve();
    });
    expect(state).toBe('copied');
    act(() => { vi.advanceTimersByTime(100); });
    expect(state).toBe('idle');
  });
});