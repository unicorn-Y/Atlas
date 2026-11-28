import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { FileDiff, LoaderCircle, RotateCcw, ShieldCheck, ShieldX } from 'lucide-react';
import { useAtlasStore } from '../../store/useAtlasStore';
import { agentSkillsApi, type AgentSkillRelation, type SkillProposal } from '../../services/persistentApi';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { EmptyState, SectionTitle } from './shared';
import type { PersistentAgentRecord } from '../../services/persistentApi';

const RELATION_LABEL: Record<string, string> = localizeTable({
  adopted: '已采纳', learned: '学到', suggested: '建议', default_enabled: '默认开',
});
const STATUS_LABEL: Record<string, { text: string; className: string }> = localizeTable({
  pending: { text: t("待审查"), className: 'bg-brand-soft text-fg' },
  applied: { text: t("已应用"), className: 'bg-ok-soft text-fg' },
  rejected: { text: t("已拒绝"), className: 'bg-danger-soft text-danger' },
  stale: { text: t("已过期"), className: 'bg-sunken text-fg-3' },
});

/** Skills：该 Agent 的技能开关（关系表）+ 技能提案审查（diff / approve / reject / rollback）。 */
export default function AgentSkillsTab({ apiBaseUrl, agent, onToast }: {
  apiBaseUrl: string; agent: PersistentAgentRecord; onToast: (text: string) => void;
}) {
  const globalSkills = useAtlasStore((state) => state.skills);
  const setAgentSkills = useAtlasStore((state) => state.setAgentSkills);
  const [relations, setRelations] = useState<AgentSkillRelation[]>([]);
  const [proposals, setProposals] = useState<SkillProposal[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const base = apiBaseUrl;
  const agentId = agent.id;

  const reload = useCallback(async () => {
    setLoading(true);
    const [skills, review] = await Promise.all([
      agentSkillsApi.list(base, agentId).catch(() => null),
      agentSkillsApi.proposals(base).catch(() => null),
    ]);
    if (skills) setRelations(skills.relations);
    if (review) setProposals(review.proposals);
    setLoading(false);
  }, [base, agentId]);
  useEffect(() => { void reload(); }, [reload]);

  // 开关列表 = 关系表 ∪ 全局技能目录（没进关系表的展示为可添加）。
  const rows = useMemo(() => {
    const known = new Map(relations.map((relation) => [relation.skill_name, relation]));
    const names = Array.from(new Set(relations.map((relation) => relation.skill_name).concat(globalSkills.map((skill) => skill.name))));
    return names.map((name) => ({ name, relation: known.get(name) }));
  }, [relations, globalSkills]);

  const toggle = async (name: string, enabled: boolean) => {
    setBusy(true);
    const existing = relations.find((relation) => relation.skill_name === name);
    const batch = existing
      ? relations.map((relation) => relation.skill_name === name ? Object.assign({}, relation, { enabled }) : relation)
      : relations.concat([{ skill_name: name, enabled, relation: 'adopted' as const }]);
    const ok = await setAgentSkills(agentId, batch.map(({ skill_name, enabled: on, relation, note }) => ({ skill_name, enabled: on, relation, note: note ?? undefined })));
    setBusy(false);
    onToast(ok ? t(`${name} 已${enabled ? '加入' : '移出'}这个 Agent`) : t("没有保存成功"));
    if (ok) await reload();
  };

  const act = async (proposal: SkillProposal, action: 'approve' | 'reject' | 'rollback') => {
    setBusy(true);
    try {
      if (action === 'approve') await agentSkillsApi.approve(base, proposal.proposal_id);
      else if (action === 'reject') await agentSkillsApi.reject(base, proposal.proposal_id, window.prompt('拒绝理由（可留空）') ?? '');
      else await agentSkillsApi.rollback(base, proposal.proposal_id);
      onToast(action === 'approve' ? t("提案已应用") : action === 'reject' ? t("提案已拒绝") : t("已回滚到应用前"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusy(false);
    await reload();
  };

  if (loading) return <p className="flex items-center gap-2 py-6 text-[13px] text-fg-3"><LoaderCircle size={15} className="spin" />{t("正在读取技能…")}</p>;

  return <div className="grid max-w-[760px] gap-6">
    <section aria-label={t("该 Agent 的技能")}>
      <SectionTitle hint={t("技能本体只有一份（全局技能库）")}>{t(`这个 Agent 的技能`)}</SectionTitle>
      <p className="mb-2.5 mt-1 text-[12px] leading-[1.6] text-fg-3">{t(`这里只是「这个 Agent 用哪些」的关系表。`)}</p>
      <div className="overflow-hidden rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]">
        {rows.map(({ name, relation }) => <label key={name} className="flex items-center gap-2.5 border-t border-line px-3 py-2 text-[13px] first:border-t-0">
          <input type="checkbox" checked={Boolean(relation?.enabled)} disabled={busy} onChange={(event) => void toggle(name, event.target.checked)} />
          <span className="min-w-0 flex-1 truncate text-fg" title={name}>{name}</span>
          {relation && <span className="shrink-0 rounded-full bg-raised px-2 py-0.5 text-[11px] text-fg-3 ring-1 ring-line">{RELATION_LABEL[relation.relation] ?? relation.relation}</span>}
        </label>)}
        {!rows.length && <EmptyState icon={<FileDiff size={18} />} title={t("技能库是空的")} className="py-6">{t(`先去「技能」页装点技能。`)}</EmptyState>}
      </div>
    </section>

    <section aria-label={t("技能提案审查")}>
      <SectionTitle hint={t("批准才会写入技能库，随时可以回滚")} className="flex items-center gap-1.5">
        <FileDiff size={15} />{t("技能提案")}
      </SectionTitle>
      <p className="mb-2.5 mt-1 text-[12px] leading-[1.6] text-fg-3">{t(`Agent 在干活时自己总结出的新技能。`)}</p>
      <div className="overflow-hidden rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]">
        {proposals.map((proposal) => {
          const status = STATUS_LABEL[proposal.status] ?? { text: proposal.status, className: 'bg-sunken text-fg-3' };
          const writes = proposal.diff?.writes ?? {};
          const deletes = proposal.diff?.deletes ?? [];
          return <article key={proposal.proposal_id} className="border-t border-line p-3.5 first:border-t-0">
            <header className="mb-1.5 flex flex-wrap items-center gap-2">
              <b className="min-w-0 truncate text-[13.5px] text-fg" title={proposal.skill_name}>{proposal.skill_name}</b>
              <span className={cn('shrink-0 rounded-full px-2 py-0.5 text-[11px]', status.className)}>{status.text}</span>
              {proposal.revision_hash && <span className="min-w-0 shrink truncate font-mono text-[10.5px] text-fg-3" title={proposal.revision_hash}>{proposal.revision_hash.slice(0, 10)}</span>}
              <span className="flex-1" />
              {proposal.status === 'pending' && <>
                <Button size="sm" variant="secondary" disabled={busy} onClick={() => void act(proposal, 'approve')}><ShieldCheck />{t("批准")}</Button>
                <Button size="sm" variant="ghost" disabled={busy} onClick={() => void act(proposal, 'reject')}><ShieldX />{t("拒绝")}</Button>
              </>}
              {proposal.status === 'applied' && <Button size="sm" variant="ghost" disabled={busy} onClick={() => void act(proposal, 'rollback')}><RotateCcw />{t("回滚")}</Button>}
            </header>
            {proposal.goal && <p className="m-0 mb-1 text-[12.5px] leading-[1.6] text-fg-2 [overflow-wrap:anywhere]">{proposal.goal}</p>}
            {proposal.evidence && <p className="m-0 mb-1.5 text-[12px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">{t(`依据：${proposal.evidence}`)}</p>}
            {(Object.keys(writes).length > 0 || deletes.length > 0) && <details>
              <summary className="cursor-pointer select-none text-[12px] text-fg-3 hover:text-fg-2">{t("改动明细（")}<span className="tabular-nums">{Object.keys(writes).length}</span> {t("写 /")} <span className="tabular-nums">{deletes.length}</span> {t("删）")}</summary>
              <div className="mt-2 grid gap-2">
                {Object.entries(writes).map(([path, content]) => <div key={path} className="min-w-0">
                  <p className="m-0 mb-0.5 truncate font-mono text-[11px] text-fg-3" title={path}>{path}</p>
                  <pre className="m-0 max-h-44 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-code p-2.5 font-mono text-[11.5px] leading-[1.6] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]">{content}</pre>
                </div>)}
                {deletes.map((path) => <p key={path} className="m-0 [overflow-wrap:anywhere] font-mono text-[11px] text-danger">{t(`删除 ${path}`)}</p>)}
              </div>
            </details>}
          </article>;
        })}
        {!proposals.length && <EmptyState icon={<FileDiff size={18} />} title={t("没有待审查的提案")} className="py-7">{t(`Agent 学到新技能时会出现在这里。`)}</EmptyState>}
      </div>
    </section>
  </div>;
}