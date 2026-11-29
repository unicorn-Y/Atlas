import { t } from '../../services/i18n';
import { useMemo, useState } from 'react';
import { CheckSquare, LoaderCircle, Square } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  DEFAULT_MIGRATION_LIMIT, MAX_MIGRATION_LIMIT, filterMigrationCandidates, migrationSummary,
  migrationWorkspaces, type MigrationSessionLike,
} from './migrationCandidates';

export interface MigrationCandidatesCardProps {
  readonly sessions: readonly MigrationSessionLike[];
  readonly checked: ReadonlySet<string>;
  readonly onToggle: (key: string, checked: boolean) => void;
  readonly onToggleAll?: (keys: string[], checked: boolean) => void;
  readonly limit?: number;
  readonly onLimitChange?: (limit: number) => void;
  readonly busy?: boolean;
  readonly sourceLabel?: string;
}

function formatTime(value: string | undefined): string {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
}

/**
 * Migration candidate table with workspace/device columns, free-text filter
 * and a bounded visible-row limit (the scan itself stays server-side).
 */
export default function MigrationCandidatesCard({
  sessions, checked, onToggle, onToggleAll, limit = DEFAULT_MIGRATION_LIMIT, onLimitChange, busy = false, sourceLabel,
}: MigrationCandidatesCardProps) {
  const [query, setQuery] = useState('');
  const [workspace, setWorkspace] = useState('');
  const workspaces = useMemo(() => migrationWorkspaces(sessions), [sessions]);
  const visible = useMemo(
    () => filterMigrationCandidates(sessions, { query, workspace, limit }),
    [limit, query, sessions, workspace],
  );
  const allVisibleChecked = visible.length > 0 && visible.every((session) => checked.has(session.key));

  return <section data-migration-candidates aria-label={t("历史迁移候选")} className="grid gap-2 rounded-xl border border-line p-3">
    <header className="flex flex-wrap items-center gap-2">
      <b className="text-[12.5px] text-fg">{t("历史会话候选")}</b>
      {sourceLabel ? <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3">{sourceLabel}</span> : null}
      <span className="text-[11.5px] text-fg-3">{t(migrationSummary(sessions, checked))}</span>
      <span className="flex-1" />
      <label className="flex items-center gap-1.5 text-[11.5px] text-fg-3">{t("显示条数")}
        <input aria-label={t("迁移候选显示条数")} type="number" min={1} max={MAX_MIGRATION_LIMIT} value={limit} disabled={busy}
          onChange={(event) => onLimitChange?.(Math.min(MAX_MIGRATION_LIMIT, Math.max(1, Number(event.target.value) || DEFAULT_MIGRATION_LIMIT)))}
          className="h-7 w-16 rounded-md border border-line bg-sunken px-1.5 text-[11.5px] text-fg" />
      </label>
    </header>
    <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
      <input aria-label={t("搜索迁移候选")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索标题或预览…")}
        className="h-7 min-w-40 flex-1 rounded-md border border-line bg-sunken px-2 text-[11.5px] text-fg" />
      <select aria-label={t("按工作区筛选")} value={workspace} onChange={(event) => setWorkspace(event.target.value)}
        className="h-7 max-w-52 rounded-md border border-line bg-sunken px-1.5 text-[11.5px] text-fg">
        <option value="">{t("全部工作区")}</option>
        {workspaces.map((name) => <option key={name} value={name}>{name}</option>)}
      </select>
      {onToggleAll ? <button type="button" disabled={busy || visible.length === 0} onClick={() => onToggleAll(visible.map((session) => session.key), !allVisibleChecked)}
        className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-0.5 hover:bg-hover disabled:opacity-40">
        {allVisibleChecked ? <CheckSquare size={11} /> : <Square size={11} />}{allVisibleChecked ? t("取消全选") : t("全选可见")}
      </button> : null}
    </div>
    {visible.length === 0 ? <p role="status" className="m-0 px-1 py-3 text-center text-[12px] text-fg-3">{t("没有符合筛选条件的历史会话。")}</p> : (
      <div className="overflow-auto rounded-lg border border-line">
        <table className="w-full min-w-[680px] border-collapse text-left text-[11.5px]">
          <thead>
            <tr className="bg-sunken text-fg-3">
              <th scope="col" className="w-8 px-2 py-1.5" aria-label={t("选择")} />
              <th scope="col" className="px-2 py-1.5 font-medium">{t("会话")}</th>
              <th scope="col" className="px-2 py-1.5 font-medium">{t("工作区")}</th>
              <th scope="col" className="px-2 py-1.5 font-medium">{t("设备")}</th>
              <th scope="col" className="px-2 py-1.5 text-right font-medium">{t("消息")}</th>
              <th scope="col" className="px-2 py-1.5 font-medium">{t("更新时间")}</th>
            </tr>
          </thead>
          <tbody>
            {visible.map((session) => {
              const on = checked.has(session.key);
              const disabled = busy || session.imported;
              return <tr key={session.key} data-migration-session={session.key} className={cn('border-t border-line/70 align-top', session.imported && 'opacity-70')}>
                <td className="px-2 py-1.5">
                  <input type="checkbox" aria-label={t(`选择会话 ${session.title}`)} checked={on} disabled={disabled}
                    onChange={(event) => onToggle(session.key, event.target.checked)} />
                </td>
                <td className="max-w-[280px] px-2 py-1.5">
                  <span className="block truncate font-medium text-fg" title={session.title}>{session.title}</span>
                  {session.preview ? <span className="mt-0.5 block truncate text-[10.5px] text-fg-3" title={session.preview}>{session.preview}</span> : null}
                  {session.imported ? <span className="mt-0.5 inline-block rounded bg-ok-soft px-1 py-0.5 text-[10px] text-ok">{t("已导入")}</span> : null}
                </td>
                <td className="max-w-[160px] truncate px-2 py-1.5 text-fg-2" title={session.workspace}>{session.workspaceLabel}</td>
                <td className="px-2 py-1.5 text-fg-3">{session.deviceLabel}</td>
                <td className="px-2 py-1.5 text-right tabular-nums text-fg-2">{session.messageCount}</td>
                <td className="whitespace-nowrap px-2 py-1.5 text-[10.5px] text-fg-3">{formatTime(session.modified_at)}</td>
              </tr>;
            })}
          </tbody>
        </table>
      </div>
    )}
    {sessions.length > visible.length ? <p className="m-0 text-[10.5px] text-fg-3">{t(`仅显示前 ${visible.length} 段，共 ${sessions.length} 段；调整显示条数或筛选条件查看其余会话。`)}</p> : null}
    {busy ? <p role="status" className="m-0 inline-flex items-center gap-1 text-[11.5px] text-fg-3"><LoaderCircle size={11} className="spin" />{t("正在处理…")}</p> : null}
  </section>;
}
