import { t } from '../../services/i18n';
import { Pencil, X } from 'lucide-react';
import { cn } from '../../ui/cn';

export interface ComposerEditBarProps {
  readonly open: boolean;
  /** The original user text shown truncated. */
  readonly originalText: string;
  /** Attachment / mention summary from `composerEditSummary`. */
  readonly summary?: string;
  readonly modelLabel?: string;
  readonly modeLabel?: string;
  readonly rewindAvailable?: boolean;
  readonly rewindFiles?: boolean;
  readonly onRewindFilesChange?: (value: boolean) => void;
  readonly onCancel: () => void;
  readonly disabled?: boolean;
  readonly className?: string;
}

/**
 * Edit banner for the main composer. The composer itself owns the draft; this
 * bar only communicates edit mode and the optional workspace rewind switch.
 */
export default function ComposerEditBar({
  open, originalText, summary, modelLabel, modeLabel, rewindAvailable = false,
  rewindFiles = false, onRewindFilesChange, onCancel, disabled = false, className,
}: ComposerEditBarProps) {
  if (!open) return null;
  const preview = originalText.replace(/\s+/g, ' ').trim();
  return <div data-composer-edit-bar className={cn('mb-2.5 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 pb-2.5 text-[12.5px] text-fg-2 shadow-[inset_0_-1px_0_var(--line)]', className)}>
    <span className="inline-flex items-center gap-1.5 font-medium text-brand"><Pencil size={13} aria-hidden="true" />{t("正在编辑消息")}</span>
    <span className="min-w-0 max-w-[42ch] truncate text-fg-3" title={preview}>{preview || t("（空消息）")}</span>
    {summary ? <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3">{t(summary)}</span> : null}
    {modelLabel ? <span className="text-[11px] text-fg-3">{modelLabel}</span> : null}
    {modeLabel ? <span className="text-[11px] text-fg-3">{modeLabel}</span> : null}
    <span className="flex-1" />
    {rewindAvailable ? <label className="inline-flex items-center gap-1.5 text-[11.5px] text-fg-3">
      <input type="checkbox" checked={rewindFiles} disabled={disabled} onChange={(event) => onRewindFilesChange?.(event.target.checked)} />
      {t("同时回退工作区文件")}
    </label> : null}
    <button type="button" onClick={onCancel} disabled={disabled} className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40">
      <X size={11} />{t("取消编辑")}
    </button>
    <span className="text-[10.5px] text-fg-3">{t("Enter 保存 · Esc 取消")}</span>
  </div>;
}
