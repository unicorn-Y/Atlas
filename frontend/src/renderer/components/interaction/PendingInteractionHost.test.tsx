// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PendingInteractionHost } from './PendingInteractionHost';
import { questionDraftKey, type DraftStorage } from './pendingQuestion';
import type { AgentEvent } from '../../../types/runtime';
import { cleanup, mount } from '../primitives/testUtils';

function event(data: Record<string, unknown>, id = 'ev-1'): AgentEvent {
  return { id, runId: 'run-1', sequence: 1, type: 'input.required', timestamp: '2026-01-01T00:00:00Z', data };
}

const SINGLE = event({ question: '这次要改哪个模块？', options: ['前端', '后端'] });

function memoryStorage(): DraftStorage & { data: Map<string, string> } {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => { data.set(key, value); },
    removeItem: (key) => { data.delete(key); },
  };
}

function render(overrides: Record<string, unknown> = {}) {
  const storage = (overrides.storage as DraftStorage | undefined) ?? memoryStorage();
  const onAnswerMock = vi.fn((_value: string) => undefined);
  const onAnswer = (overrides.onAnswer as ((value: string) => void) | undefined) ?? onAnswerMock;
  const onStopRunMock = vi.fn();
  const onStopRun = (overrides.onStopRun as (() => void) | undefined) ?? onStopRunMock;
  const result = mount(<PendingInteractionHost
    runId="run-1"
    events={(overrides.events as AgentEvent[] | undefined) ?? [SINGLE]}
    answers={(overrides.answers as Record<string, string> | undefined) ?? {}}
    runStatus={(overrides.runStatus as string | undefined) ?? 'waiting'}
    storage={storage}
    onAnswer={onAnswer}
    onStopRun={onStopRun}
  />);
  return { ...result, storage, onAnswer, onAnswerMock, onStopRun, onStopRunMock };
}

function button(container: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...container.querySelectorAll('button')].find((node) => node.textContent === text) as HTMLButtonElement | undefined;
}

function setText(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  act(() => {
    setter?.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

afterEach(cleanup);

describe('PendingInteractionHost', () => {
  it('renders the newest waiting question and submits the selected answer', () => {
    const { container, onAnswer } = render();
    expect(container.querySelector('[data-pending-question]')).not.toBeNull();
    act(() => { (container.querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { button(container, '提交回答')!.click(); });
    expect(onAnswer).toHaveBeenCalledWith('前端');
    expect(container.textContent).toContain('已回答');
  });

  it('submits an explicit skip as the empty string', () => {
    const { container, onAnswer } = render();
    act(() => { [...container.querySelectorAll('button')].find((node) => node.textContent?.includes('跳过这题'))!.click(); });
    act(() => { button(container, '提交回答')!.click(); });
    expect(onAnswer).toHaveBeenCalledWith('');
  });

  it('persists an unfinished draft across reopen and clears it on submit', () => {
    const storage = memoryStorage();
    const key = questionDraftKey('run-1', 'ev-1');
    const first = render({ storage });
    const input = first.container.querySelector<HTMLInputElement>('input[aria-label^="其他回答"]')!;
    setText(input, '还没想好的答案');
    expect((storage as ReturnType<typeof memoryStorage>).data.get(key)).toContain('还没想好的答案');
    cleanup();

    const second = render({ storage });
    expect(second.container.querySelector<HTMLInputElement>('input[aria-label^="其他回答"]')!.value).toBe('还没想好的答案');
    act(() => { button(second.container, '提交回答')!.click(); });
    expect(second.onAnswer).toHaveBeenCalledWith('还没想好的答案');
    expect((storage as ReturnType<typeof memoryStorage>).data.has(key)).toBe(false);
  });

  it('cancels with draft cleanup and exposes stop-run without answering', () => {
    const { container, storage, onAnswer, onStopRun } = render();
    const key = questionDraftKey('run-1', 'ev-1');
    act(() => { [...container.querySelectorAll('button')].find((node) => node.textContent?.includes('跳过这题'))!.click(); });
    expect((storage as ReturnType<typeof memoryStorage>).data.has(key)).toBe(true);
    act(() => { button(container, '取消并清理草稿')!.click(); });
    expect((storage as ReturnType<typeof memoryStorage>).data.has(key)).toBe(false);
    expect(container.textContent).toContain('已取消回答');
    expect(onAnswer).not.toHaveBeenCalled();

    act(() => { button(container, '停止任务')!.click(); });
    expect(onStopRun).toHaveBeenCalledTimes(1);
  });

  it('renders nothing for an answered, finished, proposed or plan-review request', () => {
    expect(render({ answers: { 'ev-1': '前端' } }).container.querySelector('[data-pending-question]')).toBeNull();
    cleanup();
    expect(render({ runStatus: 'completed' }).container.querySelector('[data-pending-question]')).toBeNull();
    cleanup();
    expect(render({ events: [event({ proposal: true, question: '另开会话？' })] }).container.querySelector('[data-pending-question]')).toBeNull();
    cleanup();
    expect(render({ events: [event({ intent: 'plan-review', question: '批准吗？' })] }).container.querySelector('[data-pending-question]')).toBeNull();
  });

  it('a batch question submits a JSON object', () => {
    const batch = event({
      questions: [
        { id: 'q1', question: '模块？', options: ['前端', '后端'] },
        { id: 'q2', question: '检查？', multi_select: true, options: ['lint', 'test'] },
      ],
    });
    const { container, onAnswerMock } = render({ events: [batch] });
    act(() => { (container.querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { (container.querySelectorAll('input[type="checkbox"]')[1] as HTMLInputElement).click(); });
    act(() => { button(container, '提交回答')!.click(); });
    expect(JSON.parse(String(onAnswerMock.mock.calls[0]![0]))).toEqual({ q1: '前端', q2: ['test'] });
  });
});