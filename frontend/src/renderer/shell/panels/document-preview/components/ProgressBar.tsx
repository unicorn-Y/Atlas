/** 明确的分段进度条；用于解析/渲染大文件时的可见反馈。 */
import type { ReactNode } from 'react';

export interface ProgressBarProps {
  /** 0–1；超出范围会被夹取。 */
  readonly value: number;
  /** 进度文本，例如“解析 1,200 / 4,800 行”。 */
  readonly label: string;
  /** 可选右侧操作（取消/继续）。 */
  readonly action?: ReactNode;
}

/**
 * 细进度条 + 文本 + 可选按钮。
 * @param props - 进度、说明与操作。
 * @returns 一条工具栏高度的进度行。
 */
export function ProgressBar({ value, label, action }: ProgressBarProps): ReactNode {
  const ratio = Math.max(0, Math.min(1, Number.isFinite(value) ? value : 0));
  return <div className="flex shrink-0 items-center gap-2 border-b border-line bg-sunken px-2.5 py-1 text-[10.5px] text-fg-3"
    role="status" aria-live="polite" data-document-progress>
    <span className="h-1 w-24 shrink-0 overflow-hidden rounded-full bg-hover">
      <span className="block h-full rounded-full bg-brand transition-[width] duration-150" style={{ width: `${ratio * 100}%` }} />
    </span>
    <span className="min-w-0 flex-1 truncate tabular-nums">{label}</span>
    {action}
  </div>;
}