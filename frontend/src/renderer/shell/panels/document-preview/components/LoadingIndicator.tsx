/** 统一的加载占位；文字必须说明正在做什么，不用裸转圈。 */
import { LoaderCircle } from 'lucide-react';
import type { ReactNode } from 'react';

export interface LoadingIndicatorProps {
  readonly label: string;
  /** 可选进度/细节行，例如“已渲染 12 / 80 页”。 */
  readonly detail?: string;
}

/**
 * 居中加载提示。
 * @param props - 主文案与可选细节。
 * @returns 带旋转图标的占位。
 */
export function LoadingIndicator({ label, detail }: LoadingIndicatorProps): ReactNode {
  return <p role="status" aria-live="polite" className="m-0 grid min-h-0 flex-1 place-items-center gap-2 p-6 text-[12.5px] text-fg-3">
    <span className="flex items-center gap-2"><LoaderCircle size={14} className="animate-spin" />{label}</span>
    {detail !== undefined && <span className="text-[11px] text-fg-3/80">{detail}</span>}
  </p>;
}