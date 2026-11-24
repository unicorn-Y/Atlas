// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ConversationActivity, { TimelineRow, type TimelineRowContext } from './ConversationActivity';
import { useAtlasStore } from '../store/useAtlasStore';
import type { AgentEvent } from '../../types/runtime';
import type { TimelineItem } from './timeline';
import { cleanup, click, mount } from './primitives/testUtils';

const ANSWER_KEY = 'input:run-1:call-1';

const BATCH: AgentEvent = {
  id: 'env-question-1', runId: 'run-1', sequence: 1, type: 'input.required',
  timestamp: '2026-11-21T10:00:00Z',
  data: {
    event_id: ANSWER_KEY,
    questions: [
      { id: 'q1', header: '目标', question: '这次要改哪个模块？', options: [{ label: '前端' }, { label: '后端' }] },
      { id: 'q2', header: '范围', question: '要跑哪些检查？', multi_select: true, options: ['lint', 'test'] },
    ],
  },
};

function run(status = 'waiting', events: AgentEvent[] = [BATCH]) {
  return {
    id: 'run-1', conversationId: 'conv-1', title: 'test', status, phase: 'executing',
    startedAt: '2026-11-21T10:00:00Z', updatedAt: '2026-11-21T10:00:00Z', lastEventSequence: 1, events,
  };
}

let answerInput: ReturnType<typeof vi.fn>;
let stopTask: ReturnType<typeof vi.fn>;

function installStore({ acceptsAnswer = true, status = 'waiting' }: { acceptsAnswer?: boolean; status?: string } = {}) {
  answerInput = vi.fn((_runId: string, eventId: string, text: string) => {
    // Mirrors useAtlasStore.answerInput: the answer is recorded only after the
    // socket accepts it. `acceptsAnswer: false` simulates a dropped response.
    if (!acceptsAnswer) return;
    useAtlasStore.setState((state) => ({ answers: { ...state.answers, [eventId]: text } }));
  });
  stopTask = vi.fn();
  useAtlasStore.setState({
    apiBaseUrl: 'http://api', connected: true, activeRunId: 'run-1', activeConversationId: 'conv-1',
    answers: {}, runs: [run(status)] as never,
    answerInput: answerInput as never, stopTask: stopTask as never,
  });
}

function renderActivity(events: AgentEvent[] = [BATCH]) {
  return mount(<ConversationActivity events={events} store={useAtlasStore.getState()} username="User" setTab={vi.fn()} />);
}

function setValue(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  act(() => {
    setter?.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

function submit(container: HTMLElement): void {
  const form = container.querySelector('form')!;
  act(() => { form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); });
}

beforeEach(() => {
  window.localStorage.clear();
  installStore();
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('ConversationActivity input.required → PendingQuestionRow', () => {
  it('renders one card, submits multi-select plus custom text through input.response and shows the submitted summary', () => {
    const { container } = renderActivity();
    expect(container.querySelectorAll('[data-pending-question]')).toHaveLength(1);
    expect(container.textContent).toContain('这次要改哪个模块？');

    act(() => { (container.querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { (container.querySelectorAll('input[type="checkbox"]')[1] as HTMLInputElement).click(); });
    setValue(container.querySelectorAll<HTMLInputElement>('input[aria-label^="其他回答"]')[1]!, 'bench');
    submit(container);

    expect(answerInput).toHaveBeenCalledTimes(1);
    expect(answerInput.mock.calls[0]).toEqual([
      'run-1', ANSWER_KEY, JSON.stringify({ q1: '前端', q2: ['test', 'bench'] }),
    ]);
    expect(container.textContent).toContain('已回答');
    expect(container.textContent).toContain('Atlas 的问题已回答');
    expect(container.textContent).toContain('前端');
    expect(container.textContent).toContain('bench');
    expect(container.querySelector('form')).toBeNull();
  });

  it('shows the stored answer as submitted when the run event re-renders', () => {
    useAtlasStore.setState({ answers: { [ANSWER_KEY]: JSON.stringify({ q1: '后端', q2: ['lint'] }) } });
    const { container } = renderActivity();
    expect(container.textContent).toContain('已回答');
    expect(container.textContent).toContain('后端');
    expect(container.querySelector('form')).toBeNull();
  });

  it('cancels with draft cleanup and does not send an input.response', () => {
    const { container } = renderActivity();
    setValue(container.querySelector<HTMLInputElement>('input[aria-label^="其他回答"]')!, '还没想好');
    const key = `atlas.pending-question.run-1.${ANSWER_KEY}`;
    expect(window.localStorage.getItem(key)).toContain('还没想好');

    click([...container.querySelectorAll('button')].find((node) => node.textContent === '取消并清理草稿')!);
    expect(window.localStorage.getItem(key)).toBeNull();
    expect(container.textContent).toContain('已取消回答');
    expect(answerInput).not.toHaveBeenCalled();
  });

  it('shows the failed state and keeps the draft when the response never leaves', () => {
    installStore({ acceptsAnswer: false });
    const { container } = renderActivity();
    act(() => { (container.querySelector('input[type="radio"]') as HTMLInputElement).click(); });
    act(() => { (container.querySelectorAll('input[type="checkbox"]')[0] as HTMLInputElement).click(); });
    submit(container);

    expect(answerInput).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('回答没有送达后端');
    expect(container.querySelector('form')).not.toBeNull();
    expect(container.textContent).toContain('提交回答');
  });

  it('stops the waiting run through the existing stopTask path and clears the draft', () => {
    const { container } = renderActivity();
    setValue(container.querySelector<HTMLInputElement>('input[aria-label^="其他回答"]')!, '草稿');
    click([...container.querySelectorAll('button')].find((node) => node.textContent === '停止任务')!);
    expect(stopTask).toHaveBeenCalledTimes(1);
    expect(window.localStorage.getItem(`atlas.pending-question.run-1.${ANSWER_KEY}`)).toBeNull();
  });

  it('never offers an answer once the run finished', () => {
    installStore({ status: 'completed' });
    const { container } = renderActivity();
    expect(container.textContent).toContain('任务已经结束');
    expect(container.querySelector('form')).toBeNull();
    expect(container.querySelector('[data-pending-question]')).toBeNull();
  });

  it('keeps proposal and plan-review branches on their existing cards', () => {
    const proposal: AgentEvent = {
      id: 'proposal-1', runId: 'run-1', sequence: 1, type: 'input.required', timestamp: '2026-11-21T10:00:00Z',
      data: { event_id: 'input:run-1:proposal', proposal: true, title: '分开做', description: '建议另开会话', task: 'do it' },
    };
    const planReview: AgentEvent = {
      id: 'plan-review-1', runId: 'run-1', sequence: 2, type: 'input.required', timestamp: '2026-11-21T10:00:00Z',
      data: { event_id: 'input:run-1:plan', intent: 'plan-review', plan: { goal: '发布报告', subtasks: [{ title: '生成' }] } },
    };
    const proposalView = renderActivity([proposal]);
    expect(proposalView.container.textContent).toContain('建议另开会话');
    expect(proposalView.container.querySelector('[data-pending-question]')).toBeNull();
    expect(proposalView.container.textContent).not.toContain('提交回答');
    cleanup();

    const planView = renderActivity([planReview]);
    expect(planView.container.textContent).toContain('按计划执行');
    expect(planView.container.querySelector('[data-pending-question]')).toBeNull();
    expect(planView.container.textContent).not.toContain('提交回答');
  });

  it('renders one card per question row instead of duplicating the newest question', () => {
    const second: AgentEvent = {
      id: 'env-question-2', runId: 'run-1', sequence: 2, type: 'input.required', timestamp: '2026-11-21T10:01:00Z',
      data: { event_id: 'input:run-1:call-2', question: '第二个问题？', options: ['A', 'B'] },
    };
    const { container } = renderActivity([BATCH, second]);
    expect(container.querySelectorAll('[data-pending-question]')).toHaveLength(2);
    expect(container.textContent).toContain('这次要改哪个模块？');
    expect(container.textContent).toContain('第二个问题？');
  });

  it('the registry node renders through TimelineRow with the backend event id as the answer key', () => {
    useAtlasStore.setState({ answers: { [ANSWER_KEY]: '前端' } });
    const item: TimelineItem = { kind: 'question', id: BATCH.id, event: BATCH };
    const context = {
      events: [BATCH], store: useAtlasStore.getState(), username: 'User', setTab: vi.fn(), busy: false,
    } as unknown as TimelineRowContext;
    const { container } = mount(<TimelineRow item={item} context={context} firstInTurn last />);
    expect(container.textContent).toContain('已回答');
  });
});