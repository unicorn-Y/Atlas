// @vitest-environment happy-dom
import { act, useReducer } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PendingQuestionCard } from './PendingQuestionCard';
import { createQuestionDraft, parsePendingQuestions, pendingQuestionReducer, type PendingQuestionState } from './pendingQuestion';
import { cleanup, mount } from '../primitives/testUtils';

const QUESTIONS = parsePendingQuestions({
  questions: [
    { id: 'q1', header: '目标', question: '这次要改哪个模块？', options: [{ label: '前端', description: '渲染层' }, { label: '后端' }] },
    { id: 'q2', header: '范围', question: '要跑哪些检查？', multi_select: true, options: ['lint', 'test'] },
  ],
});

function setText(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  act(() => {
    setter?.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

function Harness({ initial, onSubmit, onCancel, onStopRun }: {
  initial?: (state: PendingQuestionState) => PendingQuestionState;
  onSubmit?: () => void;
  onCancel?: () => void;
  onStopRun?: () => void;
}) {
  const [state, dispatch] = useReducer(pendingQuestionReducer, undefined, () => {
    const base = createQuestionDraft(QUESTIONS);
    return initial ? initial(base) : base;
  });
  return <PendingQuestionCard state={state} dispatch={dispatch} onSubmit={onSubmit} onCancel={onCancel} onStopRun={onStopRun} />;
}

function field(container: HTMLElement, id: string): HTMLElement {
  return container.querySelector<HTMLElement>(`[data-question-id="${id}"]`)!;
}

afterEach(cleanup);

describe('PendingQuestionCard', () => {
  it('renders a labelled radiogroup and a checkbox group, keeping submit disabled until complete', () => {
    const { container } = mount(<Harness />);
    expect(container.querySelector('[role="radiogroup"]')?.getAttribute('aria-labelledby')).toBe('pending-title-q1');
    expect(container.querySelector('[role="group"]')).not.toBeNull();
    const submit = [...container.querySelectorAll('button')].find((node) => node.textContent === '提交回答') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);

    act(() => { (field(container, 'q1').querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { (field(container, 'q2').querySelectorAll('input[type="checkbox"]')[1] as HTMLInputElement).click(); });
    expect(submit.disabled).toBe(false);
  });

  it('submits a complete draft and reports the answers it was given', () => {
    const onSubmit = vi.fn();
    const { container } = mount(<Harness onSubmit={onSubmit} />);
    act(() => { (field(container, 'q1').querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { (field(container, 'q2').querySelector('input[type="checkbox"]') as HTMLInputElement).click(); });
    act(() => { ([...container.querySelectorAll('button')].find((node) => node.textContent === '提交回答') as HTMLButtonElement).click(); });
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('accepts a custom answer in place of a single choice', () => {
    const { container } = mount(<Harness />);
    const custom = field(container, 'q1').querySelector<HTMLInputElement>('input[aria-label^="其他回答"]')!;
    setText(custom, '桌面端');
    expect(custom.value).toBe('桌面端');
    const radio = field(container, 'q1').querySelector<HTMLInputElement>('input[type="radio"]')!;
    expect(radio.checked).toBe(false);
  });

  it('explicit skip counts as answered and can be undone', () => {
    const { container } = mount(<Harness />);
    const skip = (id: string) => [...field(container, id).querySelectorAll('button')].find((node) => node.textContent?.includes('跳过'))!;
    act(() => { skip('q1').click(); });
    act(() => { skip('q2').click(); });
    expect(skip('q1').getAttribute('aria-pressed')).toBe('true');
    const submit = [...container.querySelectorAll('button')].find((node) => node.textContent === '提交回答') as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    act(() => { skip('q1').click(); });
    expect(skip('q1').getAttribute('aria-pressed')).toBe('false');
    expect(submit.disabled).toBe(true);
  });

  it('renders the failed state as an alert with a retry, and disables edits while submitting', () => {
    const { container } = mount(<Harness initial={(state) => ({ ...state, status: 'failed', error: '连接中断' })} />);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('连接中断');
    cleanup();
    const busy = mount(<Harness initial={(state) => ({ ...state, status: 'submitting' })} />);
    expect(busy.container.textContent).toContain('提交中…');
    expect([...busy.container.querySelectorAll('input')].every((input) => input.disabled)).toBe(true);
    expect([...busy.container.querySelectorAll('button')].every((button) => button.disabled)).toBe(true);
  });

  it('renders an answered summary and a cancelled note with a reopen action', () => {
    const submitted = mount(<Harness initial={(state) => ({
      ...state,
      status: 'submitted',
      answers: { ...state.answers, q1: { selected: ['前端'], custom: '', skipped: false }, q2: { selected: [], custom: 'bench', skipped: false } },
    })} />);
    expect(submitted.container.textContent).toContain('已回答');
    expect(submitted.container.textContent).toContain('前端');
    expect(submitted.container.textContent).toContain('bench');
    expect(submitted.container.querySelector('form')).toBeNull();
    cleanup();

    const cancelled = mount(<Harness initial={(state) => ({ ...state, status: 'cancelled' })} />);
    expect(cancelled.container.textContent).toContain('草稿已清理');
    const reopen = [...cancelled.container.querySelectorAll('button')].find((node) => node.textContent === '重新打开')!;
    act(() => { reopen.click(); });
    expect(cancelled.container.querySelector('form')).not.toBeNull();
  });

  it('cancels and stops the run through the owner callbacks', () => {
    const onCancel = vi.fn();
    const onStopRun = vi.fn();
    const { container } = mount(<Harness onCancel={onCancel} onStopRun={onStopRun} />);
    const byText = (text: string) => [...container.querySelectorAll('button')].find((node) => node.textContent === text)!;
    act(() => { byText('取消并清理草稿').click(); });
    expect(onCancel).toHaveBeenCalledTimes(1);
    act(() => { byText('停止任务').click(); });
    expect(onStopRun).toHaveBeenCalledTimes(1);
  });
});