import { localizeTable, t } from '../../services/i18n';
/** 计划任务的会话只读卡片。 */
import type { ReactNode } from 'react';
import { CalendarClock, MessageSquareText, Timer } from 'lucide-react';
import { cn } from '../../ui/cn';
import { projectScheduledTurn, scheduledTurnOutcome } from './schedule-turn.ts';
import type { AtlasScheduleRecord, TaskStatus } from './task-record.ts';
import { formatScheduleRelative, nextRunParts } from './schedule-format.ts';

const STATUS_TEXT: Record<TaskStatus, string> = localizeTable({
  active: '进行中',
  paused: '已暂停',
  disabled: '已禁用',
});

const STATUS_TONE: Record<TaskStatus, string> = {
  active: 'bg-brand-soft text-fg',
  paused: 'bg-sunken text-fg-3',
  disabled: 'bg-sunken text-fg-3',
};

/**
 * 把一条计划任务渲染成会话里可读的卡片。
 *
 * 只读：没有按钮，不触发任何请求。对应 DSH `ScheduleTurnCard` 的投影层；
 * Atlas 会话插槽接线不在本任务范围，所以该组件由任务详情页复用展示。
 */
export function ScheduleTurnCard({
  record, now = Date.now(), hostZone, className,
}: {
  readonly record: AtlasScheduleRecord;
  readonly now?: number;
  readonly hostZone?: string;
  readonly className?: string;
}): ReactNode {
  const projection = projectScheduledTurn(record, now, hostZone);
  if (projection === undefined) return null;
  const nextRun = projection.nextRunAt === ''
    ? { absolute: '未排期', relative: '' }
    : nextRunParts(projection.nextRunAt, now);
  const lastRun = projection.lastRunAt === ''
    ? '尚未运行'
    : `${formatScheduleRelative(projection.lastRunAt, now)}（${scheduledTurnOutcome(projection)}）`;
  return (
    <article
      className={cn('grid gap-2.5 rounded-xl bg-sunken p-3.5 text-[12.5px] ring-1 ring-line', className)}
      aria-label={t(`计划任务卡片：${projection.title}`)}
    >
      <header className="flex items-center gap-2">
        <CalendarClock size={15} className="shrink-0 text-brand" />
        <b className="min-w-0 flex-1 truncate text-[13.5px] font-medium text-fg">{projection.title}</b>
        <span className={cn('shrink-0 rounded-full px-2 py-0.5 text-[10.5px]', STATUS_TONE[projection.status])}>
          {STATUS_TEXT[projection.status]}
        </span>
      </header>
      {projection.promptFirstLine !== '' && (
        <p className="m-0 flex items-start gap-1.5 text-fg-2" title={projection.prompt}>
          <MessageSquareText size={13} className="mt-0.5 shrink-0 text-fg-3" />
          <span className="min-w-0 truncate">{projection.promptFirstLine}</span>
        </p>
      )}
      <dl className="m-0 grid gap-1 text-[11.5px] tabular-nums text-fg-3">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <dt className="shrink-0">{t(`频率`)}</dt>
          <dd className="m-0 min-w-0 text-fg-2">{projection.frequency}</dd>
        </div>
        <div className="flex flex-wrap items-baseline gap-x-2">
          <dt className="shrink-0">{t(`下次运行`)}</dt>
          <dd className="m-0 min-w-0 text-fg-2">
            <time dateTime={projection.nextRunAt || undefined}>{nextRun.absolute}</time>
            {nextRun.relative !== '' && <span className="ml-1.5 text-fg-3">{nextRun.relative}</span>}
          </dd>
        </div>
        <div className="flex flex-wrap items-baseline gap-x-2">
          <dt className="shrink-0">{t(`上次运行`)}</dt>
          <dd className="m-0 min-w-0 text-fg-2">{lastRun}</dd>
        </div>
      </dl>
      <footer className="flex flex-wrap items-center gap-1 text-[10.5px] text-fg-3">
        <Timer size={11} />
        {t("任务")} <span className="font-mono">{projection.taskId}</span> {t("· 只读投影")}
      </footer>
    </article>
  );
}

export default ScheduleTurnCard;