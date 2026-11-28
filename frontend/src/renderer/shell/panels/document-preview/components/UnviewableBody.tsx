/** 不可预览 / 尚未接入的统一空状态。 */
import { t } from '../../../../services/i18n';
import { FileQuestion, X } from 'lucide-react';
import type { ReactNode } from 'react';
import { cn } from '../../../../ui/cn';

export interface UnviewableBodyProps {
  /** 解码后的文件名或路径。 */
  readonly path?: string;
  /** 明确的原因；不要用“未知错误”糊过去。 */
  readonly reason: string;
  /** 可选关闭回调。 */
  readonly onClose?: () => void;
  /** 额外标题。 */
  readonly title?: string;
  readonly className?: string;
}

/**
 * 展示“这个文件看不了”的原因。
 * @param props - 路径、原因与可选的关闭按钮。
 * @returns 居中的空状态。
 */
export function UnviewableBody({ path, reason, onClose, title = t("无法预览"), className }: UnviewableBodyProps): ReactNode {
  return (
    <div role="status" data-document-unviewable className={cn('grid min-h-0 flex-1 place-items-center overflow-auto bg-sunken/40 p-6', className)}>
      <div className="flex max-w-md flex-col items-center gap-2 text-center">
        <FileQuestion size={28} className="text-fg-3" aria-hidden />
        <p className="m-0 text-[13.5px] font-medium text-fg">{title}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{reason}</p>
        {path !== undefined && <code className="mt-1 max-w-full truncate rounded-md bg-code px-2 py-1 font-mono text-[11px] text-fg-3">{path}</code>}
        {onClose !== undefined && <button type="button" onClick={onClose}
          className="mt-2 inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[12px] text-fg-2 hover:bg-hover hover:text-fg">
          <X size={12} />{t("关闭")}
        </button>}
      </div>
    </div>
  );
}