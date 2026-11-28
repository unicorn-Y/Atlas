/** 预览工具栏的“引用到对话”按钮；宿主没接回调时不渲染。 */
import { t } from '../../../../services/i18n';
import { Quote } from 'lucide-react';
import type { ReactNode } from 'react';

export interface CitationButtonProps {
  /** 点击后由 Body 构造引用；不传则不渲染。 */
  readonly onClick?: () => void;
  /** 无障碍标题；默认“引用到对话”。 */
  readonly title?: string;
  /** 是否显示文字，默认只显示图标。 */
  readonly withLabel?: boolean;
}

/**
 * 引用按钮。
 * @param props - 回调与标题。
 * @returns 工具栏按钮，或 null。
 */
export function CitationButton({ onClick, title = t("引用到对话"), withLabel = false }: CitationButtonProps): ReactNode {
  if (onClick === undefined) return null;
  return <button type="button" onClick={onClick} title={title} aria-label={title} data-cite-to-chat
    className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-1 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">
    <Quote size={12} />{withLabel && t("引用")}
  </button>;
}