import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { TaskEditorDraft } from './TaskEditorFields.tsx';
import { newTaskDraft, TaskEditorFields } from './TaskEditorFields.tsx';

const FIXED_NOW = Date.UTC(2026, 0, 1, 0, 0, 0);
const noop = (_draft: TaskEditorDraft): void => undefined;

function draft(overrides: Partial<TaskEditorDraft> = {}): TaskEditorDraft {
  return {
    ...newTaskDraft(FIXED_NOW),
    name: '每日早报',
    prompt: '总结今天的新闻',
    timeZone: 'Asia/Shanghai',
    ...overrides,
  };
}

describe('TaskEditorFields', () => {
  it('renders the name, prompt, frequency, time zone, and a computed preview', () => {
    const html = renderToStaticMarkup(
      <TaskEditorFields
        draft={draft({ frequency: 'daily', dailyTime: '09:00' })}
        onChange={noop}
        now={FIXED_NOW}
        systemZone="UTC"
      />,
    );
    expect(html).toContain('aria-label="计划任务字段"');
    for (const label of ['名称', '指令', '重复', '时区', '触发预览']) {
      expect(html).toContain(label);
    }
    expect(html).toContain('每天 09:00');
    expect(html).toContain('Asia/Shanghai');
  });

  it('shows a blocking error for an invalid advanced cron expression', () => {
    const html = renderToStaticMarkup(
      <TaskEditorFields
        draft={draft({ frequency: 'advanced', cron: '* * * *' })}
        onChange={noop}
        now={FIXED_NOW}
        systemZone="UTC"
      />,
    );
    expect(html).toContain('cron 表达式无效');
    expect(html).toContain('role="alert"');
  });

  it('explains why the time zone is disabled for fixed intervals', () => {
    const html = renderToStaticMarkup(
      <TaskEditorFields
        draft={draft({ frequency: 'minutely', interval: '5' })}
        onChange={noop}
        now={FIXED_NOW}
        systemZone="UTC"
      />,
    );
    expect(html).toContain('固定间隔按绝对秒数运行，不使用时区。');
    expect(html).toContain('每 5 分钟');
  });
});