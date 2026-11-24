import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import GoalPlanPanel from './GoalPlanPanel';

const jsonResponse = (payload: unknown) => ({ ok: true, status: 200, json: async () => payload });

const PLAN_EVENTS: AgentEvent[] = [{
  id: 'plan-1', runId: 'run-1', sequence: 1, type: 'run.plan.updated', timestamp: '2026-11-21T10:00:00.000Z',
  data: { plan: { subtasks: [
    { id: 'a', title: '改接口', status: 'completed' },
    { id: 'b', title: '跑测试', status: 'in_progress' },
    { id: 'c', title: '写文档', status: 'pending' },
  ] } },
}];

const GOAL = {
  goal: {
    text: '让前端测试全部通过', status: 'active', turns_used: 3, max_turns: 20,
    subgoals: ['修构建', '跑测试'], completed_subgoals: [1],
  },
};

const GOALS = {
  goals: [
    {
      id: 'g1', name: '持续目标一', goal: '把构建修好', goal_status: 'active', run_count: 2,
      goal_progress: {
        turns_used: 2, max_turns: 10, subgoals: ['写代码', '跑测试'], completed_subgoals: [1],
        completed_count: 1, needs_plan: true, plan_attempts: 1, max_plan_attempts: 2,
      },
    },
    {
      id: 'g2', name: '已完成目标', goal: '已经完成', goal_status: 'done',
      goal_progress: { turns_used: 20, max_turns: 20 },
    },
  ],
};

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
}

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  const tree = renderer.toJSON();
  return `${JSON.stringify(tree)}\n${flatten(tree)}`;
}

function mockApi(overrides?: { goals?: () => Promise<unknown> }): ReturnType<typeof vi.fn> {
  return vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/api/goals')) return overrides?.goals ? await overrides.goals() : jsonResponse(GOALS);
    if (url.includes('/api/conversations/') && url.endsWith('/goal')) {
      if (init?.method === 'POST') return jsonResponse({ output: 'ok', goal: GOAL.goal });
      return jsonResponse(GOAL);
    }
    throw new Error(`unexpected ${url}`);
  });
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('GoalPlanPanel', () => {
  it('renders Plan Mode progress, goal budgets, and remaining turns', async () => {
    const fetchMock = mockApi();
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<GoalPlanPanel apiBaseUrl="http://127.0.0.1:8765" connected conversationId="c1"
        events={PLAN_EVENTS} onToast={vi.fn()} refreshKey="run-1:running" />);
    });
    await flush();
    const text = textOf(renderer);
    expect(text).toContain('计划模式');
    expect(text).toContain('改接口');
    expect(text).toContain('跑测试');
    expect(text).toContain('1/3 步完成');
    expect(text).toContain('让前端测试全部通过');
    expect(text).toContain('第 3 / 20 轮');
    expect(text).toContain('剩余 17 轮');
    expect(text).toContain('持续目标一');
    expect(text).toContain('第 2 / 10 轮');
    expect(text).toContain('剩余 8 轮');
    expect(text).toContain('已用 1/2 轮');
    expect(text).toContain('里程碑 1/2 完成');
    expect(renderer.root.findAllByProps({ role: 'progressbar' }).length).toBeGreaterThanOrEqual(3);
  });

  it('calls the real goal pause route and shows a disabled reason for finished goals', async () => {
    const fetchMock = mockApi();
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<GoalPlanPanel apiBaseUrl="http://127.0.0.1:8765" connected conversationId="c1"
        events={[]} onToast={vi.fn()} />);
    });
    await flush();
    const standing = renderer.root.findByProps({ 'aria-label': '持续目标' });
    const pause = standing.findAllByType('button').find((button) => button.children.includes('暂停'))!;
    expect(pause.props.disabled).toBe(false);
    await act(async () => { pause.props.onClick(); });
    await flush();
    const pauseCall = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/api/goals/g1/pause'));
    expect(pauseCall).toBeDefined();
    expect((pauseCall![1] as RequestInit).method).toBe('POST');

    const doneGoal = renderer.root.findByProps({ 'data-standing-goal': 'g2' });
    const donePause = doneGoal.findAllByType('button').find((button) => button.children.includes('暂停'))!;
    expect(donePause.props.disabled).toBe(true);
    expect(textOf(renderer)).toContain('目标已达成，不能再暂停或继续。');
  });

  it('keeps the panel usable when one goal endpoint fails and shows an alert', async () => {
    const fetchMock = mockApi({ goals: async () => { throw new Error('goal list offline'); } });
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<GoalPlanPanel apiBaseUrl="http://127.0.0.1:8765" connected conversationId="c1"
        events={[]} onToast={vi.fn()} />);
    });
    await flush();
    const text = textOf(renderer);
    expect(text).toContain('持续目标读取失败');
    expect(text).toContain('goal list offline');
    expect(text).toContain('让前端测试全部通过');
  });

  it('does not fetch when the backend is disconnected and states why', async () => {
    const fetchMock = mockApi();
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<GoalPlanPanel apiBaseUrl="http://127.0.0.1:8765" connected={false} conversationId="c1"
        events={[]} onToast={vi.fn()} />);
    });
    await flush();
    expect(fetchMock).not.toHaveBeenCalled();
    const text = textOf(renderer);
    expect(text).toContain('后端未连接，无法读取或暂停持续目标。');
  });
});