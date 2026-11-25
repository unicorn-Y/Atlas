// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ThoughtTranslation } from './ThoughtTranslation.js';
import type { TranslationChunk } from './controller.js';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root });
  act(() => root.render(element));
  return container;
}
function unmountLast(): void {
  const entry = mounted.pop();
  if (!entry) return;
  act(() => entry.root.unmount());
  entry.container.remove();
}
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  vi.useRealTimers();
});

function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
}

function controlledStream() {
  const queue: Array<TranslationChunk | null> = [];
  let wake: (() => void) | undefined;
  async function* stream() {
    for (;;) {
      if (queue.length === 0) await new Promise<void>(resolve => { wake = resolve; });
      const next = queue.shift();
      if (next === undefined || next === null) return;
      yield next;
    }
  }
  const push = (value: TranslationChunk | null): void => {
    queue.push(value);
    wake?.();
    wake = undefined;
  };
  return { stream, push };
}

describe('ThoughtTranslation', () => {
  it('sends only after the visible explicit action and keeps the original on provider failure', async () => {
    vi.useFakeTimers();
    const translate = vi.fn(async ({ text }: { text: string }) => { throw new Error(`offline for ${text.length} chars`); });
    const container = mount(<ThoughtTranslation selectedText="visible selected summary delta" selection={{ provider: 'chosen', targetLanguage: 'ja' }} translate={translate} />);
    expect(translate).not.toHaveBeenCalled();
    expect(container.textContent).toContain('visible selected summary delta');
    await act(async () => {
      button(container, '翻译已选摘要').click();
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(translate).toHaveBeenCalledWith({ provider: 'chosen', targetLanguage: 'ja', text: 'visible selected summary delta' }, expect.any(AbortSignal));
    expect(container.textContent).toContain('翻译失败，仍显示原文');
    expect(container.textContent).toContain('visible selected summary delta');
    expect(button(container, '重试翻译')).toBeTruthy();
  });

  it('shows incremental streaming translation and exposes a live toggle', async () => {
    vi.useFakeTimers();
    const sender = controlledStream();
    const translate = vi.fn(async () => 'unused');
    const container = mount(<ThoughtTranslation selectedText="实时思考内容" selection={{ provider: 'local', targetLanguage: 'zh' }}
      translate={translate} stream={sender.stream} throttleMs={100} />);
    expect(container.textContent).toContain('实时翻译：开');
    await act(async () => {
      button(container, '翻译已选摘要').click();
      await vi.advanceTimersByTimeAsync(700);
    });
    expect(translate).not.toHaveBeenCalled();
    sender.push({ seq: 1, delta: '实时' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(container.textContent).toContain('实时');
    sender.push({ seq: 2, delta: '译文' });
    sender.push(null);
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    expect(container.textContent).toContain('实时译文');
    expect(container.querySelector('[data-translation-state]')?.getAttribute('data-translation-state')).toBe('ready');
    expect(button(container, '实时翻译：开').getAttribute('aria-pressed')).toBe('true');
    act(() => { button(container, '实时翻译：开').click(); });
    expect(container.textContent).toContain('实时翻译：关');
    expect(button(container, '实时翻译：关').getAttribute('aria-pressed')).toBe('false');
  });

  it('cancels an in-flight streaming request from the visible control', async () => {
    vi.useFakeTimers();
    const sender = controlledStream();
    const container = mount(<ThoughtTranslation selectedText="可取消思考" selection={{ provider: 'local', targetLanguage: 'zh' }}
      translate={vi.fn()} stream={sender.stream} />);
    await act(async () => {
      button(container, '翻译已选摘要').click();
      await vi.advanceTimersByTimeAsync(700);
    });
    sender.push({ seq: 1, delta: '半句' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { button(container, '取消翻译').click(); });
    expect(container.textContent).toContain('已取消，仍显示原文');
    expect(container.textContent).toContain('可取消思考');
    sender.push({ seq: 2, delta: '迟到译文' });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(container.textContent).not.toContain('迟到译文');
  });

  it('releases the pending request on unmount without calling the provider', async () => {
    vi.useFakeTimers();
    const translate = vi.fn(async () => 'late');
    const container = mount(<ThoughtTranslation selectedText="卸载思考" selection={{ provider: 'local', targetLanguage: 'zh' }} translate={translate} />);
    act(() => { button(container, '翻译已选摘要').click(); });
    unmountLast();
    await vi.advanceTimersByTimeAsync(2000);
    expect(translate).not.toHaveBeenCalled();
  });
});