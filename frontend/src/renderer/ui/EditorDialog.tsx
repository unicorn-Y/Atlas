import { t } from '../services/i18n';
import type { FormEventHandler, ReactNode } from 'react';
import { LoaderCircle, X } from 'lucide-react';
import { Button } from './Button';
import { Dialog } from './Dialog';

export function EditorDialog({ title, description, children, onClose, onSubmit, submitLabel, busyLabel = '正在保存…', submitVariant = 'primary', busy = false, disabled = false, submitDisabled = false, error, secondaryAction }: {
  title: string;
  description?: string;
  children: ReactNode;
  onClose: () => void;
  onSubmit: FormEventHandler<HTMLFormElement>;
  submitLabel: string;
  busyLabel?: string;
  submitVariant?: 'primary' | 'danger';
  busy?: boolean;
  disabled?: boolean;
  submitDisabled?: boolean;
  error?: string;
  /** 可选副操作（例如“保存并运行”），和主保存并列，不触发表单提交。 */
  secondaryAction?: { label: string; onClick: () => void; disabled?: boolean; title?: string };
}) {
  return <Dialog open withinParent onOpenChange={(open) => { if (!open && !busy) onClose(); }} label={title} initialFocus=".editor-dialog-body :is(input, select, textarea):not([type=hidden]):not(:disabled)" className="w-[min(680px,calc(100vw-32px))]">
    <form className="flex max-h-[min(760px,calc(100dvh-64px))] min-w-0 flex-col bg-overlay" onSubmit={onSubmit} aria-busy={busy}>
      <header className="flex shrink-0 items-start gap-3 border-b border-line px-5 py-4 sm:px-6">
        <div className="min-w-0 flex-1">
          <h2 className="m-0 text-[19px] font-semibold tracking-tight text-heading [overflow-wrap:anywhere]">{title}</h2>
          {description && <p className="mb-0 mt-1 max-w-[55ch] text-[12.5px] leading-relaxed text-fg-2">{description}</p>}
        </div>
        <Button type="button" size="icon-sm" variant="ghost" aria-label={t("关闭编辑器")} disabled={busy} onClick={onClose}><X /></Button>
      </header>
      <div className="editor-dialog-body min-h-0 min-w-0 overflow-auto overscroll-contain px-5 py-4 sm:px-6">
        <fieldset disabled={busy || disabled} className="m-0 min-w-0 border-0 p-0">
          {children}
        </fieldset>
      </div>
      <footer className="grid shrink-0 gap-3 border-t border-line bg-overlay px-5 py-3 sm:px-6">
        {error && <p role="alert" className="m-0 max-h-20 overflow-auto rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] leading-relaxed text-danger [overflow-wrap:anywhere]">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button type="button" variant="ghost" disabled={busy} onClick={onClose}>{t(`取消`)}</Button>
          {secondaryAction && (
            <Button
              type="button"
              variant="secondary"
              disabled={busy || disabled || secondaryAction.disabled}
              title={secondaryAction.title}
              onClick={secondaryAction.onClick}
            >
              {secondaryAction.label}
            </Button>
          )}
          <Button type="submit" variant={submitVariant} disabled={busy || disabled || submitDisabled}>
            {busy && <LoaderCircle className="animate-spin" />}
            {busy ? busyLabel : submitLabel}
          </Button>
        </div>
      </footer>
    </form>
  </Dialog>;
}