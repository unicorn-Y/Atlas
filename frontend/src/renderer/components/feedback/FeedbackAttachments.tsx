import { t } from '../../services/i18n';
import { AlertCircle, CheckCircle2, LoaderCircle, Paperclip, X } from 'lucide-react';
import { cn } from '../../ui/cn';

export type AttachmentDisplayStatus = 'pending' | 'uploading' | 'ready' | 'error';

export interface FeedbackAttachmentStatus {
  readonly status: AttachmentDisplayStatus;
  /** 0–100 while `uploading`; ignored otherwise. */
  readonly progress?: number;
  readonly error?: string;
}

export interface FeedbackAttachmentsProps {
  readonly paths: readonly string[];
  readonly statuses?: Readonly<Record<string, FeedbackAttachmentStatus>>;
  readonly hint?: boolean;
  readonly emptyLabel?: string;
  readonly className?: string;
  /** Remove one path reference (the file on disk is never deleted). */
  readonly onRemove?: (path: string) => void;
  readonly removingPath?: string;
}

function StatusIcon({ status }: { status: AttachmentDisplayStatus }) {
  if (status === 'uploading' || status === 'pending') return <LoaderCircle size={11} className="spin shrink-0 text-brand" aria-hidden="true" />;
  if (status === 'error') return <AlertCircle size={11} className="shrink-0 text-danger" aria-hidden="true" />;
  return <CheckCircle2 size={11} className="shrink-0 text-ok" aria-hidden="true" />;
}

/** Attachment paths with per-path status/progress; paths are references, never uploaded bytes. */
export default function FeedbackAttachments({
  paths, statuses, hint = true, emptyLabel, className, onRemove, removingPath,
}: FeedbackAttachmentsProps) {
  return <section aria-label={t("附件")} data-feedback-attachments className={cn('rounded-lg border border-line p-3', className)}>
    <div className="flex items-center gap-1.5 text-[12px] font-medium">
      <Paperclip size={13} aria-hidden="true" />
      {t("附件（路径引用）")}
    </div>
    {hint ? <p className="mt-1 text-[11px] leading-5 text-fg-3">
      {t("只记录本机 Atlas 数据目录（DATA_ROOT）内已存在的文件路径，不会上传或复制文件内容；单个文件不超过 32 MB，每张工单最多 20 个。")}
    </p> : null}
    {paths.length === 0 ? <p className="mt-2 text-[11px] text-fg-3">{emptyLabel ?? t("尚未添加附件。")}</p> : (
      <ul aria-label={t("附件路径列表")} className="mt-2 grid gap-1">
        {paths.map((path) => {
          const state: FeedbackAttachmentStatus = statuses?.[path] ?? { status: 'ready' };
          return <li key={path} data-attachment-path={path} data-attachment-status={state.status} className="grid gap-0.5">
            <span className="flex min-w-0 items-center gap-1.5">
              <StatusIcon status={state.status} />
              <span className="min-w-0 flex-1 break-all font-mono text-[11px] text-fg-2">{path}</span>
              {state.status === 'uploading' ? <span className="shrink-0 text-[10.5px] tabular-nums text-fg-3">{state.progress ?? 0}%</span> : null}
              {onRemove ? <button type="button" aria-label={t(`移除附件 ${path}`)} data-remove-attachment={path}
                disabled={removingPath === path}
                onClick={() => onRemove(path)}
                className="shrink-0 rounded p-0.5 text-fg-3 hover:bg-hover hover:text-danger disabled:opacity-40">
                <X size={11} />
              </button> : null}
            </span>
            {state.status === 'uploading' ? <span className="ml-4 h-1 overflow-hidden rounded-full bg-line"><span className="block h-full rounded-full bg-brand" style={{ width: `${Math.min(100, Math.max(0, state.progress ?? 0))}%` }} /></span> : null}
            {state.error ? <span className="ml-4 text-[10.5px] text-danger">{state.error}</span> : null}
          </li>;
        })}
      </ul>
    )}
  </section>;
}
