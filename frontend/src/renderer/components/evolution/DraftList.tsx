import { t } from '../../services/i18n';
import { GitBranch, Hammer, LoaderCircle, ScrollText } from 'lucide-react';
import { SuggestionBadge } from './ParitySuggestions';
import type { EvolutionDraft, ParitySuggestion } from '../../services/evolutionApi';
import { Button } from '../../ui/Button';

/** 任务书草稿：批准后由后端建隔离分支 + worktree，永不自动合并 main。 */
export default function DraftList({ drafts, busyId, onApprove, onGenerate, generating }: {
  drafts: EvolutionDraft[];
  busyId: string;
  onApprove: (draft: EvolutionDraft) => void;
  onGenerate: () => void;
  generating: boolean;
}) {
  return <div>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <Button variant="ghost" size="sm" disabled={generating || busyId !== ''}
        onClick={onGenerate} aria-label={t("按当前建议生成任务书草稿")}>
        {generating ? <LoaderCircle className="animate-spin" /> : <ScrollText />}
        {generating ? t("正在生成…") : t("按建议生成草稿")}
      </Button>
      <span className="text-[11.5px] leading-[1.5] text-fg-3">{t(`批准 = 创建隔离分支施工，合并永远需要人工确认。`)}</span>
    </div>
    <ul className="m-0 list-none rounded-xl p-0">
      {drafts.map((draft) => {
        const approved = draft.status === 'approved';
        const busy = busyId === draft.id || generating;
        const suggestion = draft.suggestion === 'UPGRADE' || draft.suggestion === 'REPLACE' ? draft.suggestion : null;
        return <li key={draft.id} className="rounded-lg px-2 py-2 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]">
          <div className="flex min-w-0 items-center gap-2">
            {suggestion && <SuggestionBadge suggestion={suggestion as ParitySuggestion} />}
            <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-fg" title={draft.title}>{draft.title}</span>
            {approved
              ? <span className="flex shrink-0 items-center gap-1 rounded-full bg-ok-soft px-2 py-0.5 text-[11px] text-ok">
                  <GitBranch size={11} />{t("已批准")}
                </span>
              : <Button variant="ghost" size="sm" className="shrink-0 px-2" disabled={busy}
                  onClick={() => onApprove(draft)} aria-label={t(`批准任务书 ${draft.title}`)}>
                  {busyId === draft.id ? <LoaderCircle size={13} className="animate-spin" /> : <Hammer size={13} />}
                  {busyId === draft.id ? t("正在批准…") : t("批准施工")}
                </Button>}
          </div>
          {draft.acceptance && <p className="m-0 mt-1 pl-1 text-[12px] leading-[1.5] text-fg-3">{draft.acceptance}</p>}
          <p className="m-0 mt-0.5 truncate pl-1 text-[11.5px] text-fg-3" title={`${draft.source_repo}${draft.created ? ` · ${draft.created.replace('T', ' ')}` : ''}${draft.path ? ` · ${draft.path}` : ''}`}>
            {draft.source_repo}{draft.created ? ` · ${draft.created.replace('T', ' ')}` : ''}
            {draft.path ? ` · ${draft.path}` : ''}
          </p>
          {draft.atlas_integration_point && <p className="m-0 mt-0.5 truncate pl-1 text-[11.5px] text-fg-3" title={draft.atlas_integration_point}>
            {t("集成点：")}<span className="font-mono">{draft.atlas_integration_point}</span>
          </p>}
          {approved && draft.branch && <p className="m-0 mt-0.5 flex items-center gap-1 pl-1 text-[11.5px] text-ok">
            <GitBranch size={11} className="shrink-0" /><span className="min-w-0 truncate font-mono" title={draft.branch}>{draft.branch}</span>
          </p>}
        </li>;
      })}
      {!drafts.length && <li className="px-2 py-2 text-[12.5px] text-fg-3">
        {t("还没有任务书草稿。检查上游后点「按建议生成草稿」，或批准前先看上面的对标建议。")}
      </li>}
    </ul>
  </div>;
}