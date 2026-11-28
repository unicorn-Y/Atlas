// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { summarizeHookRuns, type HookRunEntry } from '../timeline';
import { TurnHookSummary, hookSummaryLabel } from './TurnHookSummary';
import { cleanup, click, mount } from '../primitives/testUtils';

afterEach(cleanup);

const hooks: HookRunEntry[] = [
  { id: 'h-1', name: 'SessionStart', event: 'SessionStart', sourceKind: 'user', status: 'success', durationMs: 12 },
  { id: 'h-2', name: 'lint-check', event: 'PostToolUse', sourceKind: 'project', status: 'failed', durationMs: 1250 },
  { id: 'h-3', name: 'UserPromptSubmit', event: 'UserPromptSubmit', sourceKind: 'plugin', status: 'blocked', durationMs: 7 },
];

describe('TurnHookSummary', () => {
  it('renders nothing for a turn that executed no hooks', () => {
    const { container } = mount(<TurnHookSummary aggregate={summarizeHookRuns([])} />);
    expect(container.innerHTML).toBe('');
  });

  it('labels the anchor with total and failure counts', () => {
    const aggregate = summarizeHookRuns(hooks);
    expect(hookSummaryLabel(aggregate)).toBe('本轮 3 个 Hook · 1 失败 · 1 已阻止');
    const { container } = mount(<TurnHookSummary aggregate={aggregate} />);
    const anchor = container.querySelector('[data-turn-hook-summary]')!;
    expect(anchor.textContent).toContain('本轮 3 个 Hook · 1 失败');
    expect(anchor.getAttribute('title')).toBe('钩子');
    expect(anchor.getAttribute('aria-label')).toContain('钩子');
  });

  it('opens a popover with name, source, status and duration only', () => {
    const { container } = mount(<TurnHookSummary aggregate={summarizeHookRuns([
      ...hooks,
      { id: 'h-4', name: 'Stop', event: 'Stop', sourceKind: 'unknown', status: 'timed_out', durationMs: 12_500 },
    ])} />);
    click(container.querySelector('[data-turn-hook-summary]')!);
    const content = document.body.querySelector('[role="dialog"]')!;
    expect(content.getAttribute('aria-label')).toBe('钩子');
    expect(content.textContent).toContain('SessionStart');
    expect(content.textContent).toContain('lint-check');
    expect(content.textContent).toContain('用户');
    expect(content.textContent).toContain('工作区');
    expect(content.textContent).toContain('插件');
    expect(content.textContent).toContain('已完成');
    expect(content.textContent).toContain('失败');
    expect(content.textContent).toContain('已阻止');
    expect(content.textContent).toContain('已超时');
    expect(content.textContent).toContain('12ms');
    expect(content.textContent).toContain('1.25s');
    expect(content.textContent).toContain('12.5s');
    expect(content.textContent).not.toContain('SECRET_TOKEN');
    expect(content.textContent).not.toContain('C:\\secret');
    const list = content.querySelector('ul')!;
    expect(list.className).toContain('overflow-y-auto');
    expect(list.className).toContain('max-h-64');
  });

  it('uses semantic colors for failure, timeout, cancellation and block states', () => {
    const { container } = mount(<TurnHookSummary aggregate={summarizeHookRuns([
      { id: 'a', name: 'a', event: 'Stop', sourceKind: 'user', status: 'failed' },
      { id: 'b', name: 'b', event: 'Stop', sourceKind: 'user', status: 'timed_out' },
      { id: 'c', name: 'c', event: 'Stop', sourceKind: 'user', status: 'cancelled' },
      { id: 'd', name: 'd', event: 'Stop', sourceKind: 'user', status: 'blocked' },
      { id: 'e', name: 'e', event: 'Stop', sourceKind: 'user', status: 'running' },
    ])} />);
    click(container.querySelector('[data-turn-hook-summary]')!);
    const content = document.body.querySelector('[role="dialog"]')!;
    expect(content.querySelectorAll('.text-danger').length).toBe(3);
    expect(content.querySelectorAll('.text-warn').length).toBe(1);
    expect(content.querySelectorAll('.text-brand').length).toBe(1);
  });
});