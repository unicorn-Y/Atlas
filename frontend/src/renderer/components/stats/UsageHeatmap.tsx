import { t } from '../../services/i18n';
import { useState } from 'react';
import type { UsageRow } from '@atlas/backend-adapter';
import { cn } from '../../ui/cn';
import { heatmapCells, type AppUsageHeatmap } from './stats-usage';

const formatTokens = (value: number) => value >= 1_000_000
  ? `${(value / 1_000_000).toFixed(1)}M`
  : value >= 1000 ? `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)}k` : String(value);

/** Five discrete intensity levels mapped to --brand mixes; 0 tokens stays a flat empty cell. */
export const HEAT_LEVELS = [
  'color-mix(in srgb, var(--brand) 14%, transparent)',
  'color-mix(in srgb, var(--brand) 32%, transparent)',
  'color-mix(in srgb, var(--brand) 54%, transparent)',
  'color-mix(in srgb, var(--brand) 76%, transparent)',
  'var(--brand)',
];

export interface UsageHeatmapProps {
  /** Legacy daily usage rows (`YYYY-MM-DD` keys). */
  readonly rows: readonly UsageRow[];
  /** ZCode-shaped 52-week heatmap; wins over `rows` when it has tokens. */
  readonly heatmap?: AppUsageHeatmap | null;
  readonly className?: string;
}

function parseDay(key: string): Date {
  const [year, month, day] = key.split('-').map(Number);
  return new Date(year, (month ?? 1) - 1, day ?? 1);
}

/**
 * GitHub-style annual activity calendar with daily, weekly and cumulative
 * readings. Accepts either the legacy daily ledger rows or the app-stats
 * heatmap so both data paths render identically.
 */
export default function UsageHeatmap({ rows, heatmap, className }: UsageHeatmapProps) {
  const [mode, setMode] = useState<'daily' | 'weekly' | 'cumulative'>('daily');
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const cells = heatmapCells(heatmap);
  const snapshotCells = new Map(cells.map((cell) => [cell.date, cell]));
  const snapshot = cells.length > 0 && (
    (heatmap?.maxTokens ?? 0) > 0 || cells.some((cell) => cell.totalTokens > 0)
  );
  let start: Date;
  let end: Date;
  if (snapshot) {
    const first = heatmap?.startDate ?? cells[0].date;
    const last = heatmap?.endDate ?? cells[cells.length - 1].date;
    start = parseDay(first);
    end = parseDay(last);
  } else {
    const monday = new Date(today);
    monday.setDate(today.getDate() - ((today.getDay() + 6) % 7));
    start = new Date(monday);
    start.setDate(monday.getDate() - 51 * 7);
    end = new Date(monday);
    end.setDate(monday.getDate() + 6);
  }

  const byDay = new Map(rows.map((row) => [row.key, row]));
  const days: Array<{ key: string; nice: string; date: Date; tokens: number; runs: number; tools: number }> = [];
  for (let cursor = new Date(start); cursor <= end; cursor.setDate(cursor.getDate() + 1)) {
    const clone = new Date(cursor);
    const key = `${clone.getFullYear()}-${String(clone.getMonth() + 1).padStart(2, '0')}-${String(clone.getDate()).padStart(2, '0')}`;
    const cell = snapshotCells.get(key);
    const row = byDay.get(key);
    days.push({
      key,
      nice: key.slice(5),
      date: clone,
      tokens: cell?.totalTokens ?? (row ? row.input_tokens + row.output_tokens : 0),
      runs: cell?.turnCount ?? row?.runs ?? 0,
      tools: cell?.toolCallCount ?? 0,
    });
  }
  const cycle = days.filter((day) => day.date <= today);
  const weeks: Array<typeof days> = [];
  for (let index = 0; index < days.length; index += 7) weeks.push(days.slice(index, index + 7));
  const visible = mode === 'daily' ? days : mode === 'weekly'
    ? weeks.map((week) => {
      const first = week[0];
      return { ...first, key: `week-${first.key}`, nice: `周起 ${first.nice}`, tokens: week.reduce((sum, day) => sum + day.tokens, 0), runs: week.reduce((sum, day) => sum + day.runs, 0), tools: week.reduce((sum, day) => sum + day.tools, 0) };
    })
    : days.reduce<Array<(typeof days)[number]>>((result, day) => {
      const previous = result[result.length - 1];
      result.push({ ...day, tokens: (previous?.tokens ?? 0) + day.tokens, runs: (previous?.runs ?? 0) + day.runs, tools: (previous?.tools ?? 0) + day.tools });
      return result;
    }, []);
  const max = Math.max(heatmap?.maxTokens ?? 0, ...visible.filter((day) => day.date <= today).map((day) => day.tokens), 0);
  const level = (count: number) => (count <= 0 || max <= 0 ? 0 : Math.min(5, Math.ceil((count / max) * 5)));
  const activeDays = cycle.filter((day) => day.tokens > 0).length;

  return <figure data-usage-heatmap className={className ? `m-0 ${className}` : 'm-0 rounded-2xl card-surface px-4 pt-3 pb-2'}>
    <figcaption className="mb-3 flex flex-wrap items-baseline justify-between gap-2 text-[12px] text-fg-3">
      <span>{snapshot ? t(`应用用量热力图（${heatmap?.startDate ?? ''} 至 ${heatmap?.endDate ?? ''}）`) : t(`近 52 周活动（输入 + 输出 token）`)}</span>
      <div className="flex items-center gap-1" role="group" aria-label={t("热力图统计方式")}>
        {([['daily', '每日'], ['weekly', '每周'], ['cumulative', '累计']] as const).map(([value, caption]) => <button key={value} type="button" aria-pressed={mode === value} onClick={() => setMode(value)} className={cn('rounded px-1.5 py-0.5', mode === value ? 'bg-selected text-fg' : 'hover:bg-hover')}>{t(caption)}</button>)}
        <span className="ml-1 tabular-nums">{t(`活跃 ${activeDays} 天`)}</span>
      </div>
    </figcaption>
    <div className="scroll-contain overflow-x-auto">
      <div className={cn('grid grid-flow-col gap-[3px]', mode === 'weekly' ? 'grid-rows-1' : 'grid-rows-7')} style={{ gridAutoColumns: '12px' }}>
        {visible.map((day) => day.date > today
          ? <span key={day.key} className="size-3 rounded-[3px] opacity-0" aria-hidden />
          : <span key={day.key} role="img" aria-label={t(`${day.nice}：${formatTokens(day.tokens)} token，${day.runs} 轮`)}
            title={t(`${day.nice} · ${formatTokens(day.tokens)} token · ${day.runs} 轮${day.tools ? ` · ${day.tools} 次工具` : ''}`)}
            className="size-3 rounded-[3px] border border-line"
            style={{ background: level(day.tokens) ? HEAT_LEVELS[level(day.tokens) - 1] : undefined }} />)}
      </div>
    </div>
    <div className="mt-2 flex items-center justify-end gap-1.5 text-[11px] text-fg-3">
      <span>{t(`少`)}</span>{HEAT_LEVELS.map((color, index) => <span key={index} className="size-3 rounded-[3px] border border-line" style={{ background: color }} />)}<span>{t(`多`)}</span>
    </div>
  </figure>;
}
