import { localizeTable, t } from '../../services/i18n';
import { Anchor } from 'lucide-react';
import { Popover, PopoverContent, PopoverTrigger } from '../primitives/Popover';
import { formatHookDuration, type HookRunStatus, type HookSourceKind, type TurnHookAggregate } from '../timeline';

const STATUS_LABEL: Record<HookRunStatus, string> = localizeTable({
  success: '已完成', blocked: '已阻止', failed: '失败',
  timed_out: '已超时', cancelled: '已取消', running: '运行中',
});
const STATUS_TONE: Record<HookRunStatus, string> = {
  success: 'text-fg-3',
  blocked: 'text-warn',
  failed: 'text-danger',
  timed_out: 'text-danger',
  cancelled: 'text-danger',
  running: 'text-brand',
};
const SOURCE_LABEL: Record<HookSourceKind, string> = localizeTable({
  user: '用户', project: '工作区', plugin: '插件', unknown: '未知',
});

/** Anchor copy, e.g. `本轮 3 个 Hook · 1 失败`. */
export function hookSummaryLabel(aggregate: TurnHookAggregate): string {
  const parts = [`本轮 ${aggregate.total} 个 Hook`];
  if (aggregate.failed) parts.push(`${aggregate.failed} 失败`);
  if (aggregate.blocked) parts.push(`${aggregate.blocked} 已阻止`);
  if (aggregate.cancelled) parts.push(`${aggregate.cancelled} 已取消`);
  if (aggregate.running) parts.push(`${aggregate.running} 运行中`);
  return parts.join(' · ');
}

/**
 * One turn's hook executions as a footer anchor. The popover only answers
 * "what ran, where from, did it misbehave, how long" — commands, script paths,
 * stdin/stdout and tool inputs stay out of the DOM entirely.
 */
export function TurnHookSummary({ aggregate }: { aggregate: TurnHookAggregate }) {
  if (!aggregate.hooks.length) return null;
  const label = hookSummaryLabel(aggregate);
  return <div className="my-2 flex justify-start">
    <Popover>
      <PopoverTrigger asChild>
        <button type="button" title={t("钩子")} aria-label={t(`钩子：${label}`)} data-turn-hook-summary
          className="pressable inline-flex h-7 items-center gap-1.5 rounded-lg border border-line bg-card px-2 text-[11.5px] tabular-nums text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-brand">
          <Anchor size={13} aria-hidden="true" />
          <span>{label}</span>
        </button>
      </PopoverTrigger>
      <PopoverContent side="top" align="start" label={t("钩子")} className="w-80 max-w-[calc(100vw-2rem)]">
        <div className="px-2 pb-1 pt-2 text-[11px] font-medium tabular-nums text-fg-3">{t(`钩子`)}</div>
        <ul className="m-0 max-h-64 list-none overflow-y-auto p-0" aria-label={t("本轮 Hook 执行明细")}>
          {aggregate.hooks.map((hook, index) => <li key={`${hook.id}-${index}`}
            className="flex items-center gap-2 rounded-md px-2 py-1.5 text-[12px]">
            <span className="min-w-0 flex-1 truncate text-fg" title={hook.name}>{hook.name}</span>
            <span className="shrink-0 text-[11px] text-fg-3">{SOURCE_LABEL[hook.sourceKind]}</span>
            <span className={cnStatus(STATUS_TONE[hook.status])}>{STATUS_LABEL[hook.status]}</span>
            <span className="w-12 shrink-0 text-right tabular-nums text-[11px] text-fg-3">{formatHookDuration(hook.durationMs) || '—'}</span>
          </li>)}
        </ul>
      </PopoverContent>
    </Popover>
  </div>;
}

function cnStatus(tone: string): string {
  return `shrink-0 text-[11px] ${tone}`;
}

export default TurnHookSummary;