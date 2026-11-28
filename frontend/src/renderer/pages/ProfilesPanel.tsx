import { localizeTable, t } from '../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { Plus, Trash2, UserCog } from 'lucide-react';
import type { AgentProfile, ModelInfo, SkillInfo } from '@atlas/backend-adapter';
import { backend } from '../store/useAtlasStore';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';
import styles from '../App.module.css';

const BUILT_IN = new Set(['default', 'architect', 'reviewer']);
const EFFORTS = localizeTable([['', '跟随模型'], ['minimal', '最低'], ['low', '低'], ['medium', '中'], ['high', '高']] as const);
const splitList = (value: string) => value.split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean);

interface Draft { id?: string; name: string; description: string; instructions: string; model: string; reasoning_effort: string; mode: 'act' | 'plan'; active_skills: string[]; allow: string; deny: string; limitTools: boolean }

const toDraft = (profile?: AgentProfile): Draft => ({
  id: profile?.id, name: profile?.name ?? '', description: profile?.description ?? '', instructions: profile?.instructions ?? '',
  model: profile?.model ?? '', reasoning_effort: profile?.reasoning_effort ?? '', mode: profile?.mode ?? 'act', active_skills: profile?.active_skills ?? [],
  allow: (profile?.tools?.allow ?? []).join(', '), deny: (profile?.tools?.deny ?? []).join(', '), limitTools: Boolean(profile?.tools?.allow),
});

/** Roles bundle instructions, model, skills, tools and mode; pick one in the composer. */
export default function ProfilesPanel({ profiles, models, skills, onChanged }: {
  profiles: AgentProfile[]; models: ModelInfo[]; skills: SkillInfo[]; onChanged: () => void;
}) {
  const [selected, setSelected] = useState<string>(profiles[0]?.id ?? '');
  const [draft, setDraft] = useState<Draft>(toDraft(profiles[0]));
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);
  useEffect(() => { if (selected !== 'new') setDraft(toDraft(profiles.find((profile) => profile.id === selected))); setConfirmDelete(false); setMessage(''); }, [selected, profiles]);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setMessage('');
    try {
      const saved = await backend.saveProfile({
        ...(draft.id ? { id: draft.id } : {}), name: draft.name.trim(), description: draft.description, instructions: draft.instructions,
        model: draft.model || null, reasoning_effort: (draft.reasoning_effort || null) as AgentProfile['reasoning_effort'], mode: draft.mode, active_skills: draft.active_skills,
        tools: { allow: draft.limitTools ? splitList(draft.allow) : null, deny: splitList(draft.deny) },
      });
      setSelected(saved.id);
      setMessage(t("已保存"));
      onChanged();
    } catch (exc) { setMessage(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const remove = async () => {
    if (!draft.id) return;
    if (!confirmDelete) { setConfirmDelete(true); return; }
    setBusy(true);
    try { await backend.deleteProfile(draft.id); setSelected(profiles.find((profile) => profile.id !== draft.id)?.id ?? ''); onChanged(); }
    catch (exc) { setMessage(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); setConfirmDelete(false); }
  };

  const field = 'h-9 w-full rounded-lg border border-line bg-sunken px-3 text-[13.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand';
  return <div className={styles.settingsPage}>
    <div className="grid grid-cols-[170px_minmax(0,1fr)] items-start gap-4">
      <nav className="grid min-w-0 content-start gap-2" aria-label={t("角色列表")}>
        <div className="set-list">
          {profiles.map((profile) => <button key={profile.id} type="button" onClick={() => setSelected(profile.id)} aria-current={selected === profile.id}
            className={cn('set-row w-full min-w-0 text-left text-[13px]', selected === profile.id ? 'bg-brand-soft text-fg' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
            <span className="flex min-w-0 items-center gap-2"><UserCog size={14} className="shrink-0" aria-hidden /><span className="min-w-0 truncate">{profile.name}</span></span>
          </button>)}
        </div>
        <button type="button" onClick={() => { setSelected('new'); setDraft(toDraft()); }} aria-current={selected === 'new'}
          className={cn('pressable flex h-8 items-center gap-2 rounded-lg px-2.5 text-left text-[13px]', selected === 'new' ? 'bg-brand-soft text-fg' : 'text-brand hover:bg-hover hover:text-fg')}><Plus size={14} aria-hidden />{t("新建角色")}</button>
      </nav>
      <form onSubmit={(event) => void save(event)} className="grid content-start gap-4 text-[13px] text-fg-2">
        <div className="set-list">
          <div className="set-row">
            <div className="min-w-0"><label htmlFor="profile-name" className="text-fg">{t(`名称`)}</label><small>{t(`在角色菜单里显示`)}</small></div>
            <span className="w-[240px] min-w-0"><input id="profile-name" required value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} className={field} placeholder={t("比如：前端工程师")} /></span>
          </div>
          <div className="set-row">
            <div className="min-w-0"><label htmlFor="profile-description" className="text-fg">{t(`一句话说明`)}</label><small>{t(`可选`)}</small></div>
            <span className="w-[240px] min-w-0"><input id="profile-description" value={draft.description} onChange={(event) => setDraft({ ...draft, description: event.target.value })} className={field} placeholder={t("在角色菜单里显示")} /></span>
          </div>
        </div>
        <div className="set-list">
          <div className="set-row items-start">
            <div className="min-w-0 pt-1"><label htmlFor="profile-instructions" className="text-fg">{t(`额外指令`)}</label><small>{t(`追加到系统提示`)}</small></div>
            <span className="w-[300px] min-w-0"><textarea id="profile-instructions" value={draft.instructions} onChange={(event) => setDraft({ ...draft, instructions: event.target.value })} rows={4}
              className={cn(field, 'h-auto py-2 leading-[1.6]')} placeholder={t("比如「回答前先列出要改的文件」")} /></span>
          </div>
          <div className="set-row">
            <div className="min-w-0"><label htmlFor="profile-model" className="text-fg">{t(`模型`)}</label></div>
            <span className="w-[220px] min-w-0"><select id="profile-model" value={draft.model} onChange={(event) => setDraft({ ...draft, model: event.target.value })} className={cn(field, 'pr-2')}>
              <option value="">{t(`跟随当前选择`)}</option>{models.map((model) => <option key={model.id} value={model.id}>{model.name ?? model.id}</option>)}</select></span>
          </div>
          <div className="set-row">
            <div className="min-w-0"><label htmlFor="profile-effort" className="text-fg">{t(`推理档位`)}</label></div>
            <span className="w-[150px] min-w-0"><select id="profile-effort" value={draft.reasoning_effort} onChange={(event) => setDraft({ ...draft, reasoning_effort: event.target.value })} className={cn(field, 'pr-2')}>
              {EFFORTS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></span>
          </div>
          <div className="set-row">
            <div className="min-w-0"><label htmlFor="profile-mode" className="text-fg">{t(`模式`)}</label></div>
            <span className="w-[150px] min-w-0"><select id="profile-mode" value={draft.mode} onChange={(event) => setDraft({ ...draft, mode: event.target.value as 'act' | 'plan' })} className={cn(field, 'pr-2')}>
              <option value="act">{t(`直接执行`)}</option><option value="plan">{t(`先出计划`)}</option></select></span>
          </div>
        </div>
        {skills.length > 0 && <fieldset className="grid min-w-0 gap-2"><legend className="text-[12px] font-medium text-fg-3">{t(`默认启用的技能`)}</legend>
          <div className="flex flex-wrap gap-1.5">{skills.map((skill) => {
            const on = draft.active_skills.includes(skill.name);
            return <button type="button" key={skill.name} aria-pressed={on} title={skill.description} onClick={() => setDraft({ ...draft, active_skills: on ? draft.active_skills.filter((name) => name !== skill.name) : [...draft.active_skills, skill.name] })}
              className={cn('pressable rounded-lg px-2 py-1 text-[12.5px]', on ? 'bg-brand-soft text-fg' : 'bg-sunken text-fg-3 hover:text-fg')}>{skill.name}</button>;
          })}</div></fieldset>}
        <fieldset className="grid min-w-0 gap-2"><legend className="text-[12px] font-medium text-fg-3">{t(`工具`)}</legend>
          <div className="set-list">
            <div className="set-row">
              <div className="min-w-0"><div className="text-fg">{t(`只允许下面这些工具`)}</div><small>{t(`关闭时使用默认工具集，仅受禁止列表限制`)}</small></div>
              <button type="button" role="switch" aria-checked={draft.limitTools} aria-label={t("只允许下面这些工具")} className="switch" onClick={() => setDraft({ ...draft, limitTools: !draft.limitTools })} />
            </div>
            {draft.limitTools && <div className="set-row">
              <div className="min-w-0"><label htmlFor="profile-allow" className="text-fg">{t(`允许的工具`)}</label><small>{t(`逗号分隔`)}</small></div>
              <span className="w-[240px] min-w-0"><input id="profile-allow" value={draft.allow} onChange={(event) => setDraft({ ...draft, allow: event.target.value })} className={field} placeholder="local_file, coding.repo_map" /></span>
            </div>}
            <div className="set-row">
              <div className="min-w-0"><label htmlFor="profile-deny" className="text-fg">{t(`禁止的工具`)}</label><small>{t(`逗号分隔`)}</small></div>
              <span className="w-[240px] min-w-0"><input id="profile-deny" value={draft.deny} onChange={(event) => setDraft({ ...draft, deny: event.target.value })} className={field} placeholder="local_shell, computer_mouse" /></span>
            </div>
          </div>
        </fieldset>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="submit" variant="primary" disabled={busy || !draft.name.trim()}>{draft.id ? t("保存") : t("创建角色")}</Button>
          {draft.id && !BUILT_IN.has(draft.id) && <Button variant={confirmDelete ? 'danger' : 'ghost'} disabled={busy} onClick={() => void remove()}><Trash2 />{confirmDelete ? t("确认删除") : t("删除")}</Button>}
          {draft.id && BUILT_IN.has(draft.id) && <span className="text-[12px] text-fg-3">{t(`内置角色可以改，不能删`)}</span>}
          {message && <span role="status" className={cn('text-[12.5px]', message === '已保存' ? 'text-ok' : 'text-danger')}>{message}</span>}
        </div>
      </form>
    </div>
  </div>;
}
