// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ThoughtTranslation } from './ThoughtTranslation.js';

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root });
  act(() => root.render(element));
  return container;
}
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  vi.useRealTimers();
});

describe('ThoughtTranslation', () => {
  it('sends only after the visible explicit action and keeps the original on provider failure', async () => {
    vi.useFakeTimers();
    const translate = vi.fn(async ({ text }: { text: string }) => { throw new Error(`offline for ${text.length} chars`); });
    const container = mount(<ThoughtTranslation selectedText="visible selected summary delta" selection={{ provider: 'chosen', targetLanguage: 'ja' }} translate={translate} />);
    expect(translate).not.toHaveBeenCalled();
    expect(container.textContent).toContain('visible selected summary delta');
    await act(async () => {
      (Array.from(container.querySelectorAll('button')).find(button => button.textContent === '翻译已选摘要') as HTMLButtonElement).click();
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(translate).toHaveBeenCalledWith({ provider: 'chosen', targetLanguage: 'ja', text: 'visible selected summary delta' }, expect.any(AbortSignal));
    expect(container.textContent).toContain('翻译失败，仍显示原文');
    expect(container.textContent).toContain('visible selected summary delta');
  });
});
