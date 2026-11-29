import { t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { CheckSquare, Lock, Share2, Square, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  MAX_SHARE_TURNS, selectedTurnIds, selectTurnRange, toggleTurnSelection, turnSelectionSummary,
  validateTurnSelection, type ShareTurn,
} from './turnSelection';
import { SHARE_PERMISSIONS, type SharePermission } from './shareManagement';

export interface ShareCreateInput {
  readonly turnIds: readonly string[];
  readonly permission: SharePermission;
  readonly retentionDays: number;
  readonly password: string;
  readonly includeTools: boolean;
  readonly includeThinking: boolean;
  /** Bundle task artifacts / workflow snapshots with the share when supported. */
  readonly includeArtifacts: boolean;
}

export interface ConversationShareDialogProps {
  readonly open: boolean;
  readonly turns: readonly ShareTurn[];
  readonly onClose: () => void;
  readonly onCreate: (input: ShareCreateInput) => void;
  readonly busy?: boolean;
  readonly error?: string;
  readonly defaultRetentionDays?: number;
}

const RETENTION_CHOICES = [1, 7, 30, 90, 180, 365];

/**
 * Turn-scoped conversation share dialog. The host supplies turns and performs
 * the actual hosted-share request; this component owns selection, permission,
 * retention and export flags only.
 */
export default function ConversationShareDialog({
  open, turns, onClose, onCreate, busy = false, error = '', defaultRetentionDays = 30,
}: ConversationShareDialogProps) {
  const [selected, setSelected] = useState<Set<string>>(() => new Set(turns.map((turn) => turn.id)));
  const [permission, setPermission] = useState<SharePermission>('link-view');
  const [retentionDays, setRetentionDays] = useState(defaultRetentionDays);
  const [password, setPassword] = useState('');
  const [includeTools, setIncludeTools] = useState(true);
  const [includeThinking, setIncludeThinking] = useState(false);
  const [includeArtifacts, setIncludeArtifacts] = useState(true);
  const [rangeFirst, setRangeFirst] = useState('1');
  const [rangeLast, setRangeLast] = useState(String(Math.max(1, turns.length)));

  useEffect(() => {
    if (!open) return;
    setSelected(new Set(turns.map((turn) => turn.id)));
    setPassword('');
    setRangeFirst('1');
    setRangeLast(String(Math.max(1, turns.length)));
  }, [open, turns]);

  const validation = useMemo(() => validateTurnSelection(selected), [selected]);
  const summary = useMemo(() => turnSelectionSummary(turns, selected), [selected, turns]);
  const overLimit = selected.size > MAX_SHARE_TURNS;

  if (!open) return null;

  return <section data-conversation-share className="grid gap-4 rounded-2xl bg-panel p-4 text-[13px] text-fg" aria-label={t("分享会话")}>
    <header className="flex items-start justify-between gap-3">
      <div>
        <h2 className="m-0 flex items-center gap-2 text-[15px] font-semibold text-heading"><Share2 size={16} />{t("分享会话")}</h2>
        <p className="m-0 mt-1 text-[12px] text-fg-3">{t("只分享选中的轮次；附件和工具输出可以单独排除。")}</p>
      </div>
      <button type="button" aria-label={t("关闭分享")} onClick={onClose} disabled={busy} className="rounded p-1 text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><X size={15} /></button>
    </header>

    <section aria-label={t("选择轮次")} className="grid gap-2 rounded-xl border border-line p-3">
      <div className="flex flex-wrap items-center gap-2">
        <b className="text-[12.5px]">{t("轮次范围")}</b>
        <span className="text-[11.5px] text-fg-3">{t(`共 ${turns.length} 轮`)}</span>
        <span className="flex-1" />
        <button type="button" onClick={() => setSelected(new Set(turns.map((turn) => turn.id)))} className="rounded-md px-2 py-0.5 text-[11.5px] text-fg-2 hover:bg-hover">{t("全选")}</button>
        <button type="button" onClick={() => setSelected(new Set())} className="rounded-md px-2 py-0.5 text-[11.5px] text-fg-2 hover:bg-hover">{t("全不选")}</button>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 text-[11.5px] text-fg-3">
        <span>{t("选择区间")}</span>
        <input aria-label={t("起始轮次")} type="number" min={1} max={Math.max(1, turns.length)} value={rangeFirst} onChange={(event) => setRangeFirst(event.target.value)} className="h-7 w-16 rounded-md border border-line bg-sunken px-1.5 text-[11.5px] text-fg" />
        <span>{t("到")}</span>
        <input aria-label={t("结束轮次")} type="number" min={1} max={Math.max(1, turns.length)} value={rangeLast} onChange={(event) => setRangeLast(event.target.value)} className="h-7 w-16 rounded-md border border-line bg-sunken px-1.5 text-[11.5px] text-fg" />
        <button type="button" onClick={() => setSelected(selectTurnRange(turns, Number(rangeFirst) || 1, Number(rangeLast) || 1))} className="rounded-md border border-line px-2 py-0.5 text-[11.5px] hover:bg-hover">{t("应用区间")}</button>
      </div>
      {turns.length === 0 ? <p className="m-0 text-[12px] text-fg-3">{t("当前会话还没有可分享的轮次。")}</p> : (
        <ul aria-label={t("轮次列表")} className="m-0 grid max-h-64 list-none gap-1 overflow-y-auto p-0">
          {turns.map((turn) => {
            const on = selected.has(turn.id);
            return <li key={turn.id}>
              <label data-share-turn={turn.id} className={cn('flex cursor-pointer items-start gap-2 rounded-lg px-2 py-1.5', on ? 'bg-brand-soft' : 'hover:bg-hover')}>
                {on ? <CheckSquare size={13} className="mt-0.5 shrink-0 text-brand" /> : <Square size={13} className="mt-0.5 shrink-0 text-fg-3" />}
                <input type="checkbox" className="sr-only" checked={on} onChange={() => setSelected((current) => toggleTurnSelection(current, turn.id))} />
                <span className="min-w-0 flex-1">
                  <span className="flex flex-wrap items-baseline gap-x-2">
                    <b className="font-medium text-fg">{t(`第 ${turn.index} 轮`)}</b>
                    <span className="truncate text-[12px] text-fg-2" title={turn.title}>{turn.title}</span>
                    <span className="text-[10.5px] text-fg-3">{t(`${turn.messageCount} 条消息`)}</span>
                  </span>
                  {turn.preview && turn.preview !== turn.title ? <span className="mt-0.5 block truncate text-[11px] text-fg-3">{turn.preview}</span> : null}
                </span>
              </label>
            </li>;
          })}
        </ul>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px]">
        <span className={overLimit ? 'text-danger' : 'text-fg-3'}>{summary}</span>
        {!validation.ok && selected.size > 0 ? <span className="text-danger">{t(validation.message)}</span> : null}
      </div>
    </section>

    <fieldset className="m-0 grid gap-2 border-0 p-0">
      <legend className="mb-1 text-[12.5px] font-medium">{t("访问权限")}</legend>
      <div className="grid gap-1.5 sm:grid-cols-3">
        {SHARE_PERMISSIONS.map((option) => <label key={option.id} className={cn('grid cursor-pointer gap-1 rounded-lg p-2.5 text-[12px] shadow-[inset_0_0_0_1px_var(--line)]', permission === option.id ? 'bg-brand-soft shadow-[inset_0_0_0_1.5px_var(--brand)]' : 'bg-sunken hover:bg-hover')}>
          <span className="flex items-center gap-1.5 font-medium text-fg"><input type="radio" name="share-permission" checked={permission === option.id} onChange={() => setPermission(option.id)} />{t(option.label)}</span>
          <span className="text-[11px] leading-4 text-fg-3">{t(option.description)}</span>
        </label>)}
      </div>
    </fieldset>

    <div className="grid gap-2 sm:grid-cols-2">
      <label className="grid gap-1 text-[12px] text-fg-3">{t("保留时间")}
        <select aria-label={t("分享保留时间")} value={retentionDays} onChange={(event) => setRetentionDays(Number(event.target.value))} className="h-8 rounded-lg border border-line bg-sunken px-2 text-[12px] text-fg">
          {RETENTION_CHOICES.map((days) => <option key={days} value={days}>{t(`${days} 天`)}</option>)}
        </select>
      </label>
      <label className="grid gap-1 text-[12px] text-fg-3">{t("访问口令（可选）")}
        <span className="relative">
          <Lock size={12} className="pointer-events-none absolute left-2 top-2.5 text-fg-3" />
          <input aria-label={t("分享口令")} type="password" autoComplete="new-password" value={password} maxLength={128} onChange={(event) => setPassword(event.target.value)} placeholder={t("留空表示凭链接访问")} className="h-8 w-full rounded-lg border border-line bg-sunken pl-6 pr-2 text-[12px] text-fg" />
        </span>
      </label>
    </div>

    <div className="flex flex-wrap gap-3 text-[12px] text-fg-2">
      <label className="flex items-center gap-1.5"><input type="checkbox" checked={includeTools} onChange={(event) => setIncludeTools(event.target.checked)} />{t("包含工具调用输出")}</label>
      <label className="flex items-center gap-1.5"><input type="checkbox" checked={includeThinking} onChange={(event) => setIncludeThinking(event.target.checked)} />{t("包含思考过程")}</label>
      <label className="flex items-center gap-1.5"><input type="checkbox" checked={includeArtifacts} onChange={(event) => setIncludeArtifacts(event.target.checked)} />{t("包含任务产物快照")}</label>
    </div>

    {error ? <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{error}</p> : null}

    <footer className="flex flex-wrap items-center justify-end gap-2">
      <button type="button" onClick={onClose} disabled={busy} className="rounded-lg border border-line px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover disabled:opacity-40">{t("取消")}</button>
      <button
        type="button"
        data-share-create
        disabled={busy || !validation.ok || turns.length === 0}
        onClick={() => onCreate({
          turnIds: selectedTurnIds(turns, selected),
          permission,
          retentionDays,
          password: password.trim(),
          includeTools,
          includeThinking,
          includeArtifacts,
        })}
        className="rounded-lg bg-brand px-3 py-1.5 text-[12px] font-medium text-on-primary disabled:cursor-not-allowed disabled:opacity-40"
      >{busy ? t("正在创建…") : t("创建分享链接")}</button>
    </footer>
  </section>;
}
