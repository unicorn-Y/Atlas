/** 工具栏的缺失字体提示；点击展开具体字体名。 */
import { t } from '../../../../services/i18n';
import { AlertTriangle, X } from 'lucide-react';
import { useState, type ReactNode } from 'react';

export interface FontNoticeProps {
  /** 可能缺失的字体族；为空时不渲染。 */
  readonly fonts: readonly string[];
}

/**
 * 缺失字体警告。
 * @param props - 字体列表。
 * @returns 警告按钮与可展开的详情。
 */
export function FontNotice({ fonts }: FontNoticeProps): ReactNode {
  const [open, setOpen] = useState(false);
  if (fonts.length === 0) return null;
  return <div className="relative inline-flex shrink-0" data-office-font-notice>
    <button type="button" aria-expanded={open} aria-haspopup="dialog"
      title={t(`可能有 ${fonts.length} 个字体缺失`)} onClick={() => setOpen((value) => !value)}
      className="inline-flex items-center gap-1 rounded px-1.5 py-1 text-[11px] text-warn hover:bg-warn-soft">
      <AlertTriangle size={12} />{fonts.length} {t("个字体可能缺失")}
    </button>
    {open && <div role="dialog" aria-label={t("缺失字体详情")}
      className="absolute right-0 top-full z-20 mt-1 max-h-64 w-64 overflow-auto rounded-lg border border-line bg-overlay p-3 text-[11.5px] text-fg-2 shadow-xl">
      <div className="mb-1 flex items-center gap-2">
        <b className="min-w-0 flex-1 text-[12px] text-fg">{t(`文档使用的字体`)}</b>
        <button type="button" aria-label={t("关闭字体详情")} title={t("关闭")} onClick={() => setOpen(false)}
          className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={11} /></button>
      </div>
      <p className="m-0 mb-1.5 text-[10.5px] text-fg-3">{t(`这些字体没有在当前环境检测到；排版可能与原文档不同。`)}</p>
      <ul className="m-0 grid list-none gap-1 p-0">{fonts.map((font) => <li key={font} className="truncate rounded bg-sunken px-1.5 py-0.5 font-mono text-[10.5px]" title={font}>{font}</li>)}</ul>
    </div>}
  </div>;
}