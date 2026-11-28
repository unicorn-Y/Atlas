import { localizeTable, t } from '../../services/i18n';
import { useMemo, useState } from 'react';
import { ChevronRight } from 'lucide-react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import { cn } from '../../ui/cn';
import { Empty } from './Empty';
import {
  buildTrajectoryTurns, emitAtlasNavigate, formatDurationMs, type TrajectoryEntry, type TrajectoryTurn,
} from './trajectory';

const STATE_LABEL: Record<TrajectoryEntry['state'], string> = localizeTable({
  running: '进行中', ok: '完成', failed: '失败', cancelled: '已取消', info: '记录',
});
const STATE_DOT: Record<TrajectoryEntry['state'], string> = {
  running: 'bg-brand', ok: 'bg-ok', failed: 'bg-danger', cancelled: 'bg-fg-3', info: 'bg-info',
};

function timeLabel(timestamp: string): string {
  const parsed = new Date(timestamp);
  return Number.isNaN(parsed.getTime()) ? timestamp : parsed.toLocaleTimeString();
}

function TrajectoryEntryRow({ entry }: { entry: TrajectoryEntry }) {
  const [open, setOpen] = useState(entry.state === 'failed');
  const hasDetail = Boolean(entry.tool?.inputPreview || entry.tool?.outputPreview || entry.detail);
  return <li data-trajectory-entry={entry.type} data-trajectory-state={entry.state}
    className={cn('inspector-trajectory-entry min-w-0 px-3 py-2.5', entry.state === 'failed' && 'shadow-[inset_0_0_0_1px_var(--inspector-danger)]')}>
    <div className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-x-2.5 gap-y-1">
      <span aria-hidden="true" className={cn('mt-1.5 size-2 shrink-0 rounded-full', STATE_DOT[entry.state])} />
      <b className="min-w-0 text-[12.5px] leading-[1.5] font-medium text-fg [overflow-wrap:anywhere]">{entry.label}</b>
      <span className={cn('whitespace-nowrap rounded-md bg-sunken px-1.5 py-0.5 text-[10.5px] leading-4', entry.state === 'failed' ? 'text-danger' : 'text-fg-2')}>{STATE_LABEL[entry.state]}</span>
      <div className="col-start-2 col-end-4 flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px]">
        <time className="inspector-meta whitespace-nowrap tabular-nums" dateTime={entry.timestamp}>{timeLabel(entry.timestamp)}</time>
        {entry.durationMs !== undefined && <span className="inspector-meta whitespace-nowrap tabular-nums">{t(`耗时 ${formatDurationMs(entry.durationMs)}`)}</span>}
        {(entry.file || hasDetail) && <div className="ml-auto flex flex-wrap items-center gap-1">
          {entry.file && <button type="button" onClick={() => { emitAtlasNavigate({ target: 'file', path: entry.file!.path, line: entry.file!.line }); }}
            className="pressable min-h-6 whitespace-nowrap rounded-md px-1.5 text-[11.5px] text-brand hover:bg-hover">{t("定位文件")}</button>}
          {hasDetail && <button type="button" aria-expanded={open} onClick={() => setOpen((value) => !value)}
            className="pressable min-h-6 whitespace-nowrap rounded-md px-1.5 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">{open ? t("收起详情") : t("入参/出参")}</button>}
        </div>}
      </div>
    </div>
    {entry.state === 'failed' && entry.detail && !open && <p role="alert" className="m-0 mt-1.5 whitespace-pre-wrap break-words text-[11.5px] text-danger">{entry.detail}</p>}
    {open && <div className="mt-2 grid gap-2">
      {entry.detail && entry.state !== 'failed' && <p className="m-0 whitespace-pre-wrap break-words text-[11.5px] leading-[1.6] text-fg-2">{entry.detail}</p>}
      {entry.detail && entry.state === 'failed' && <p role="alert" className="m-0 whitespace-pre-wrap break-words text-[11.5px] text-danger">{entry.detail}</p>}
      {entry.tool?.inputPreview && <div>
        <span className="inspector-meta">{t(`入参预览（已脱敏）`)}</span>
        <pre data-trajectory-input className="m-0 mt-1 max-h-44 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-code p-2 font-mono text-[11px] leading-[1.55] text-fg-2">{entry.tool.inputPreview}</pre>
      </div>}
      {entry.tool?.outputPreview && <div>
        <span className="inspector-meta">{t(`出参预览（已脱敏）`)}</span>
        <pre data-trajectory-output className={cn('m-0 mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded-lg p-2 font-mono text-[11px] leading-[1.55]', entry.state === 'failed' ? 'bg-danger-soft text-danger' : 'bg-code text-fg-2')}>{entry.tool.outputPreview}</pre>
      </div>}
    </div>}
  </li>;
}

function TrajectoryTurnBlock({ turn, conversationId, open, onToggle }: {
  turn: TrajectoryTurn; conversationId: string; open: boolean; onToggle: () => void;
}) {
  return <section data-trajectory-turn={turn.number} aria-label={t(`第 ${turn.number} 轮执行轨迹`)} className="overflow-hidden rounded-xl card-surface">
    <div className="grid min-w-0 gap-1 px-3 py-2.5">
      <button type="button" aria-expanded={open} onClick={onToggle} className="pressable flex min-h-6 min-w-0 items-start gap-1.5 rounded-md text-left">
        <ChevronRight size={14} aria-hidden="true" className={cn('mt-0.5 shrink-0 text-fg-2', open && 'rotate-90')} />
        <b className="shrink-0 text-[12.5px] font-semibold text-fg">{t(`第 ${turn.number} 轮`)}</b>
        {turn.prompt && <span className="line-clamp-2 min-w-0 text-[12px] text-fg-2 [overflow-wrap:anywhere]" title={turn.prompt}>{turn.prompt}</span>}
      </button>
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 pl-5">
        <span className="inspector-meta whitespace-nowrap tabular-nums">{t(`${turn.entries.length} 步 · ${turn.toolCount} 次工具`)}</span>
        {turn.durationMs !== undefined && <span className="inspector-meta whitespace-nowrap tabular-nums">{t(`耗时 ${formatDurationMs(turn.durationMs)}`)}</span>}
        {turn.errorCount > 0 && <span className="whitespace-nowrap rounded-md bg-danger-soft px-1.5 py-0.5 text-[10.5px] text-danger">{t(`${turn.errorCount} 处失败`)}</span>}
        <button type="button" onClick={() => { emitAtlasNavigate({ target: 'chat-turn', conversationId, turnNumber: turn.number }); }}
          className="pressable ml-auto min-h-6 whitespace-nowrap rounded-md px-1.5 text-[11.5px] text-brand hover:bg-hover">{t("定位到聊天轮次")}</button>
      </div>
    </div>
    {open && <ol className="m-0 grid list-none divide-y divide-line border-t border-line p-0">
      {turn.entries.map((entry) => <TrajectoryEntryRow key={entry.id} entry={entry} />)}
    </ol>}
  </section>;
}

/** Read-only Inspector timeline: one collapsible block per user turn, tool calls paired with durations. */
export default function TrajectoryPanel({ events, messages, conversationId, runStatus, eventsTruncated, droppedEventCount }: {
  events: AgentEvent[];
  messages?: ConversationMessage[];
  conversationId: string;
  runStatus?: string;
  eventsTruncated?: boolean;
  droppedEventCount?: number;
}) {
  const turns = useMemo(() => buildTrajectoryTurns({ events, messages, runStatus }), [events, messages, runStatus]);
  const [manualOpen, setManualOpen] = useState<Record<number, boolean>>({});
  const latest = turns[turns.length - 1]?.number;
  const isOpen = (number: number) => manualOpen[number] ?? number === latest;
  const toolCount = turns.reduce((sum, turn) => sum + turn.toolCount, 0);
  const errorCount = turns.reduce((sum, turn) => sum + turn.errorCount, 0);
  const totalDuration = turns.reduce((sum, turn) => sum + (turn.durationMs ?? 0), 0);
  if (!turns.length) {
    return <Empty title={t("这次还没有执行轨迹")} body={t("发出任务后，每一轮的工具调用、审批、计划和产物都会按 Turn 记在这里。")} />;
  }
  return <div className="inspector-panel grid gap-2.5" data-inspector-trajectory>
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <h3 className="inspector-panel-title m-0">{t(`${turns.length} 轮执行轨迹`)}</h3>
      <span className="inspector-meta">{t(`${toolCount} 次工具 · ${errorCount} 处失败${totalDuration ? ` · 累计 ${formatDurationMs(totalDuration)}` : ''}`)}</span>
    </div>
    {eventsTruncated && <p role="status" className="m-0 rounded-lg bg-warn-soft px-2.5 py-1.5 text-[11.5px] text-warn">{t(`
 事件过多，最旧的 ${droppedEventCount ?? 0} 条事件已被丢弃；下方轨迹从保留部分开始。
 `)}</p>}
    <div className="grid gap-2">
      {turns.map((turn) => <TrajectoryTurnBlock key={turn.number} turn={turn} conversationId={conversationId}
        open={isOpen(turn.number)} onToggle={() => setManualOpen((current) => ({ ...current, [turn.number]: !isOpen(turn.number) }))} />)}
    </div>
    <p className="inspector-meta m-0">{t(`工具入参和出参只显示脱敏后的预览；点击“定位文件”打开右侧预览，点击轮次标题可收起。`)}</p>
  </div>;
}