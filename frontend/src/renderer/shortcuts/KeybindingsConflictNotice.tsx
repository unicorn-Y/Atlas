import { t } from '../services/i18n';
import { SHORTCUTS } from '../services/shortcuts';
import type { KeybindingsConflictDetail, KeybindingsResolution } from '../services/keybindings';
import { cn } from '../ui/cn';
import type { KeybindingsConflictState } from './useKeybindings';

export function actionLabel(action: string): string {
  return SHORTCUTS.find((item) => item.action === action)?.label ?? action;
}

export function formatCombos(combos: string[]): string {
  return combos.length ? combos.join(' / ') : '未设置';
}

/**
 * Shared 409 / per-action replay conflict surface. Settings → 快捷键 and the
 * shortcut reference overlay both render this exact block so a conflicted save
 * keeps the same reload / retry / per-action resolution semantics everywhere.
 */
export function KeybindingsConflictNotice({
  conflict,
  replayConflicts,
  resolutions,
  onReload,
  onRetry,
  onChooseResolution,
  onApplyResolutions,
}: {
  conflict: KeybindingsConflictState | null;
  replayConflicts: KeybindingsConflictDetail[] | null;
  resolutions: Record<string, KeybindingsResolution>;
  onReload: () => void;
  onRetry: () => void;
  onChooseResolution: (action: string, resolution: KeybindingsResolution) => void;
  onApplyResolutions: () => void;
}) {
  if (!conflict) return null;
  return <div role="alert" data-keybindings-conflict className="mb-2 grid gap-2 rounded-xl border border-danger/30 bg-danger-soft px-3 py-2 text-[12.5px] text-fg">
    <p className="m-0 font-medium text-danger">{t(`保存冲突：${conflict.message}`)}</p>
    <p className="m-0 text-fg-3">{t(`本机改动仍在缓存中。重新加载会采用 keybindings.json 的最新内容；重试只重放本窗口改过的操作，其他窗口的修改会保留。`)}</p>
    <div className="flex flex-wrap gap-2">
      <button type="button" onClick={onReload} className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] hover:bg-danger/10">{t(`重新加载`)}</button>
      <button type="button" onClick={onRetry} className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] hover:bg-danger/10">{t(`用本机改动重试保存`)}</button>
    </div>
    {replayConflicts && replayConflicts.length > 0 && <div data-keybindings-replay-conflict className="grid gap-2 border-t border-danger/20 pt-2">
      <p className="m-0 font-medium">{t(`以下操作在文件里也被其他窗口改过，请逐项选择：`)}</p>
      {replayConflicts.map((item) => {
        const choice = resolutions[item.action];
        return <div key={item.action} data-conflict-action={item.action} className="grid gap-1 rounded-lg bg-surface/70 px-2 py-1.5">
          <div className="font-medium">{actionLabel(item.action)} <span className="text-fg-3">（{item.action}）</span></div>
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-fg-3">
            <span>{t("本机：")}<b className="font-medium text-fg">{formatCombos(item.local)}</b></span>
            <span>{t("文件：")}<b className="font-medium text-fg">{formatCombos(item.file)}</b></span>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              aria-pressed={choice === 'local'}
              onClick={() => onChooseResolution(item.action, 'local')}
              className={cn('rounded-md border border-danger/30 px-2 py-0.5 text-[11.5px] hover:bg-danger/10', choice === 'local' && 'bg-danger/15 font-medium')}
            >{t("保留本机")}</button>
            <button
              type="button"
              aria-pressed={choice === 'file'}
              onClick={() => onChooseResolution(item.action, 'file')}
              className={cn('rounded-md border border-danger/30 px-2 py-0.5 text-[11.5px] hover:bg-danger/10', choice === 'file' && 'bg-danger/15 font-medium')}
            >{t("采用文件")}</button>
          </div>
        </div>;
      })}
      <button
        type="button"
        disabled={replayConflicts.some((item) => !resolutions[item.action])}
        onClick={onApplyResolutions}
        className="justify-self-start rounded-md border border-danger/40 bg-danger/10 px-2 py-1 text-[11.5px] hover:bg-danger/15 disabled:opacity-50"
      >{t("按选择保存")}</button>
    </div>}
  </div>;
}