import { t } from '../../services/i18n';
import { useState } from 'react';
import { ChevronDown, FileText } from 'lucide-react';
import { SUGGESTION_LABEL, type ParityRow, type ParitySuggestion } from '../../services/evolutionApi';
import { cn } from '../../ui/cn';

const SUGGESTION_BADGE: Record<ParitySuggestion, string> = {
  KEEP: 'bg-sunken text-fg-2',
  UPGRADE: 'bg-brand-soft text-brand',
  REPLACE: 'bg-danger-soft text-danger',
};

export function SuggestionBadge({ suggestion }: { suggestion: ParitySuggestion }) {
  return <span className={`shrink-0 rounded-full px-2 py-0.5 text-[11px] ${SUGGESTION_BADGE[suggestion]}`}>
    {SUGGESTION_LABEL[suggestion]}
  </span>;
}

/** 对标建议：KEEP / UPGRADE / REPLACE，附 Atlas 现状与上游出处；补丁提案只读预览。 */
export default function ParitySuggestions({ rows, patchProposal }: { rows: ParityRow[]; patchProposal: string }) {
  const [proposalOpen, setProposalOpen] = useState(false);

  return <div>
    <ul className="m-0 list-none rounded-xl p-0">
      {rows.map((row, index) => <li key={`${row.capability_id}-${index}`} className="rounded-lg px-2 py-2 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]">
        <div className="flex min-w-0 items-center gap-2">
          <SuggestionBadge suggestion={row.suggestion} />
          <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-fg" title={row.capability}>{row.capability}</span>
          <span className="shrink-0 text-[11.5px] text-fg-3">{row.source}</span>
        </div>
        {row.why_stronger && <p className="m-0 mt-1 pl-1 text-[12px] leading-[1.5] text-fg-3">{row.why_stronger}</p>}
        <p className="m-0 mt-0.5 truncate pl-1 text-[11.5px] text-fg-3" title={`${row.repo_file || '上游文件待定位'}${row.atlas_impl ? ` · Atlas 现状：${row.atlas_impl}` : ''}`}>
          {row.repo_file ? <span className="font-mono">{row.repo_file}</span> : t("上游文件待定位")}
          {row.atlas_impl ? t(` · Atlas 现状：${row.atlas_impl}`) : t(" · Atlas 尚无对应实现")}
          {!row.advisory ? t(" · 仅记录") : ''}
        </p>
      </li>)}
      {!rows.length && <li className="px-2 py-2 text-[12.5px] text-fg-3">
        {t("暂无对标建议。检查过上游之后，这里会给出每项能力「保持 / 升级 / 替换」的判断。")}
      </li>}
    </ul>
    {patchProposal && <div className="mt-2">
      <button type="button" aria-expanded={proposalOpen} onClick={() => setProposalOpen((value) => !value)}
        className="flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-[12.5px] text-fg-2 transition-[background-color,color] duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg">
        <ChevronDown size={14} className={cn('shrink-0 transition-transform duration-150 ease-[var(--ease-out)]', proposalOpen && 'rotate-180')} />
        <FileText size={14} />{t("CORE-PARITY 补丁提案（只读预览，不会自动写入文档）")}
      </button>
      {proposalOpen && <pre className="m-0 mt-1 max-h-72 overflow-auto scroll-contain whitespace-pre-wrap rounded-lg bg-code p-3 font-mono text-[11.5px] leading-[1.6] text-fg-2">{patchProposal}</pre>}
    </div>}
  </div>;
}