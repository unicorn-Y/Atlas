import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { AtlasScheduleRecord } from './task-record.ts';
import TaskManagerPage from './TaskManagerPage.tsx';
import { ScheduleTurnCard } from './ScheduleTurnCard.tsx';

const noop = (): void => undefined;
const FIXED_NOW = Date.UTC(2026, 0, 1, 0, 0, 0);

const task: AtlasScheduleRecord = {
  id: 'daily-news',
  name: '每日早报',
  enabled: true,
  trigger: { kind: 'cron', cron_expr: '0 9 * * *', tz: 'Asia/Shanghai' },
  payload: { kind: 'agent_turn', message: '总结今天的新闻' },
  next_run_at: new Date(FIXED_NOW + 3_600_000).toISOString(),
  last_status: 'ok',
};

describe('TaskManagerPage', () => {
  it('renders the page shell and the disconnected state without fetching', () => {
    const html = renderToStaticMarkup(
      <TaskManagerPage apiBaseUrl="http://127.0.0.1:8765" connected={false} onToast={noop} />,
    );
    expect(html).toContain('计划任务');
    expect(html).toContain('后端未连接');
    expect(html).toContain('新建任务');
    expect(html).toContain('还没有计划任务');
  });
});

describe('ScheduleTurnCard', () => {
  it('renders a read-only projection of a scheduled turn', () => {
    const html = renderToStaticMarkup(<ScheduleTurnCard record={task} now={FIXED_NOW} hostZone="UTC" />);
    expect(html).toContain('计划任务卡片：每日早报');
    expect(html).toContain('每天 09:00');
    expect(html).toContain('只读投影');
    expect(html).toContain('尚未运行');
  });
});