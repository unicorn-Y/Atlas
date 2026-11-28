import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import {
  Activity, Bot, MessageSquare, Monitor, Pencil, Plus, Puzzle, Radio, RefreshCw,
  Repeat, HeartPulse, Trash2, UserCog, X, type LucideIcon,
} from 'lucide-react';
import { useAtlasStore } from '../../store/useAtlasStore';
import type { PersistentAgentRecord } from '../../services/persistentApi';
import { Button } from '../../ui/Button';
import { EditorDialog } from '../../ui/EditorDialog';
import { cn } from '../../ui/cn';
import AgentChatTab from './AgentChatTab';
import AgentIdentityTab from './AgentIdentityTab';
import AgentSkillsTab from './AgentSkillsTab';
import AgentChannelsTab from './AgentChannelsTab';
import AgentHeartbeatTab from './AgentHeartbeatTab';
import AgentAutomationsTab from './AgentAutomationsTab';
import AgentComputerTab from './AgentComputerTab';
import AgentActivityTab from './AgentActivityTab';
import { field, fieldArea, AgentMarkers, EmptyState, StatusBadge, surface } from './shared';

type AgentTab = 'chat' | 'identity' | 'skills' | 'channels' | 'heartbeat' | 'automations' | 'computer' | 'activity';
const TABS: Array<[AgentTab, string, LucideIcon]> = localizeTable([
  ['chat', '聊天', MessageSquare],
  ['identity', '身份·模型', UserCog],
  ['skills', 'Skills', Puzzle],
  ['channels', 'Channels', Radio],
  ['heartbeat', 'Heartbeat', HeartPulse],
  ['automations', 'Automations', Repeat],
  ['computer', '电脑', Monitor],
  ['activity', 'Activity', Activity],
]);

interface AgentFormState { name: string; description: string; model: string; reasoning: string; instructions: string; workspace: string }
const EMPTY_FORM: AgentFormState = { name: '', description: '', model: '', reasoning: '', instructions: '', workspace: '' };

/** Agents 面板：花名册（persistent + 内置角色分组）+ 八个详情 tab。 */
export default function AgentsPage({ apiBaseUrl, connected, onToast, username }: {
  apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; username: string;
}) {
  const agents = useAtlasStore((state) => state.agents);
  const loading = useAtlasStore((state) => state.agentsLoading);
  const error = useAtlasStore((state) => state.agentsError);
  const loadAgents = useAtlasStore((state) => state.loadAgents);
  const createAgent = useAtlasStore((state) => state.createAgent);
  const updateAgent = useAtlasStore((state) => state.updateAgent);
  const deleteAgent = useAtlasStore((state) => state.deleteAgent);
  const setAgentEnabled = useAtlasStore((state) => state.setAgentEnabled);

  const [selected, setSelected] = useState('');
  const [tab, setTab] = useState<AgentTab>('chat');
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState<AgentFormState>(EMPTY_FORM);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [editorError, setEditorError] = useState('');

  useEffect(() => { void loadAgents(); }, [loadAgents]);
  // 状态是运行投影：页面开着时低频轮询让徽标跟上。
  useEffect(() => {
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void loadAgents(); }, 15000);
    return () => window.clearInterval(timer);
  }, [loadAgents]);

  const models = useAtlasStore((state) => state.models);
  const persistent = useMemo(() => agents.filter((agent) => agent.kind === 'persistent'), [agents]);
  const roles = useMemo(() => agents.filter((agent) => agent.kind !== 'persistent'), [agents]);
  const agent = persistent.find((item) => item.id === selected) ?? roles.find((item) => item.id === selected);
  const isRole = Boolean(agent && agent.kind !== 'persistent');
  const working = persistent.filter((item) => item.status === 'working').length;

  useEffect(() => { setTab('chat'); setConfirmDelete(false); }, [selected]);
  useEffect(() => {
    if (selected || !persistent.length) return;
    setSelected(persistent[0].id);
  }, [persistent, selected]);

  const patchForm = (patch: Partial<AgentFormState>) => setForm((current) => Object.assign({}, current, patch));
  const openCreate = () => { setEditorError(''); setForm(EMPTY_FORM); setCreating(true); };
  const openEdit = (record: PersistentAgentRecord) => {
    setEditorError('');
    setForm({
      name: record.name ?? '', description: record.description ?? '', model: record.model ?? '',
      reasoning: record.reasoning_effort ?? '', instructions: record.instructions ?? '',
      workspace: record.agent?.workspace ?? '',
    });
    setEditing(true);
  };
  const submit = async () => {
    if (busy || !connected) return;
    setBusy(true);
    setEditorError('');
    const payload: Record<string, unknown> = {
      description: form.description.trim(),
      model: form.model,
      reasoning_effort: form.reasoning,
      instructions: form.instructions,
      agent: { workspace: form.workspace.trim() },
    };
    if (form.name.trim()) payload.name = form.name.trim();
    try {
      const result = creating
        ? await createAgent(Object.assign({}, payload, { kind: 'persistent' }))
        : agent ? await updateAgent(agent.id, payload) : null;
      if (!result) throw new Error(useAtlasStore.getState().agentsError || t("保存失败，请重试。"));
      setCreating(false);
      setEditing(false);
      setSelected(result.id);
      onToast(creating ? t(`Agent「${result.name}」已创建`) : t("已保存 Agent"));
    } catch (cause) { setEditorError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  };
  const remove = async () => {
    if (!agent) return;
    if (!confirmDelete) { setConfirmDelete(true); return; }
    if (await deleteAgent(agent.id)) { setSelected(''); onToast(t("Agent 已删除")); }
  };

  const formBody = <div className="grid gap-3.5">
    <label className="grid gap-1 text-[12.5px] text-fg-2">{t("名字")}
      <input required value={form.name} disabled={editing} onChange={(event) => patchForm({ name: event.target.value })}
        placeholder={t("比如：research-rabbit")} className={field} />
    </label>
    <label className="grid gap-1 text-[12.5px] text-fg-2">{t("一句话职责")}
      <input value={form.description} onChange={(event) => patchForm({ description: event.target.value })}
        placeholder={t("它负责什么、边界在哪")} className={field} />
    </label>
    <div className="editor-field-pair grid gap-3">
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("模型")}
        <select value={form.model} onChange={(event) => patchForm({ model: event.target.value })} className={field}>
          <option value="">{t(`跟随全局模型`)}</option>
          {models.map((model) => <option key={model.id} value={model.id}>{model.name || model.id}</option>)}
        </select>
      </label>
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("推理档位")}
        <select value={form.reasoning} onChange={(event) => patchForm({ reasoning: event.target.value })} className={field}>
          <option value="">{t(`默认`)}</option>
          {(['minimal', 'low', 'medium', 'high'] as const).map((effort) => <option key={effort} value={effort}>{effort}</option>)}
        </select>
      </label>
    </div>
    <label className="grid gap-1 text-[12.5px] text-fg-2">{t("常驻指令（它的长期记忆和做事方式）")}
      <textarea rows={5} value={form.instructions} onChange={(event) => patchForm({ instructions: event.target.value })}
        placeholder={t("例如：整理资料时先列出处，再总结结论")} className={cn(fieldArea, 'resize-y')} />
    </label>
    <label className="grid gap-1 text-[12.5px] text-fg-2">{t("工作目录（留空跟随主工作区）")}
      <input value={form.workspace} onChange={(event) => patchForm({ workspace: event.target.value })}
        placeholder="D:\some\folder" className={cn(field, 'font-mono text-[12px]')} />
    </label>
  </div>;

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div className="min-w-0 flex-1"><h1>Agents</h1>
        <p title={t("常驻的干系人：每个都有自己的模型、指令、技能和心跳，可以挂到渠道和自动化上。")}>{t(`常驻的干系人：每个都有自己的模型、指令、技能和心跳，可以挂到渠道和自动化上。`)}</p>
      </div>
      <div className="btns">
        <Button size="icon" variant="ghost" onClick={() => void loadAgents()} disabled={loading} aria-label={t("刷新 Agents")}>{loading ? <RefreshCw size={15} className="spin" /> : <RefreshCw size={15} />}</Button>
        <Button variant="primary" disabled={!connected} onClick={openCreate}><Plus size={15} />{t("新建 Agent")}</Button>
      </div>
    </header>

    {error && !creating && !editing && <div className="error-note" role="alert"><span className="min-w-0 [overflow-wrap:anywhere]">{error}</span><Button size="icon-sm" variant="ghost" aria-label={t("关闭错误提示")} onClick={() => void loadAgents()}><X size={15} /></Button></div>}
    {!connected && <div className="error-note">{t(`Atlas 后端未连接，列表可能不是最新的。`)}</div>}

    <div className="page-split items-start [--page-rail:272px]">
      <section aria-label={t("Agents 花名册")} className="list lg:sticky lg:top-0">
        <header className="flex items-center gap-2 px-4 py-2.5">
          <h2 className="m-0 text-[12px] font-medium text-fg-2">{t(`常驻 Agent`)}</h2>
          <span className="tabular-nums text-[11.5px] text-fg-3">{persistent.length}</span>
          <span className="flex-1" />
          <span className="flex shrink-0 items-center gap-1 text-[11px] text-fg-3"><i className={cn('size-1.5 rounded-full', working ? 'bg-brand' : 'bg-fg-3')} /><span className="tabular-nums">{t(`${working} 运行中`)}</span></span>
        </header>
        {persistent.map((item) => <button key={item.id} type="button" className="row" aria-selected={item.id === selected} onClick={() => setSelected(item.id)}>
          <span className="ico ether"><Bot size={17} /></span>
          <span className="min-w-0">
            <p title={item.name}>{item.name}</p>
            <small className="flex min-w-0 items-center gap-2"><StatusBadge status={item.status} />{item.model && <span className="min-w-0 truncate" title={item.model}>{item.model}</span>}</small>
          </span>
          <span className="when"><AgentMarkers agent={item} /></span>
        </button>)}
        {!persistent.length && <EmptyState icon={<Bot size={20} />} title={t("还没有常驻 Agent")} className="py-7">{t(`点右上角「新建 Agent」造一个。`)}</EmptyState>}
        <header className="flex items-center gap-2 border-t border-line px-4 py-2.5">
          <h2 className="m-0 text-[12px] font-medium text-fg-2">{t(`角色（内置，不可升级）`)}</h2>
          <span className="tabular-nums text-[11.5px] text-fg-3">{roles.length}</span>
        </header>
        {roles.map((item) => <button key={item.id} type="button" className="row off" aria-selected={item.id === selected} onClick={() => setSelected(item.id)}>
          <span className="ico dim"><UserCog size={17} /></span>
          <span className="min-w-0"><p title={item.name}>{item.name}</p><small title={item.description || '内置角色'}>{item.description || t("内置角色")}</small></span>
        </button>)}
        {!roles.length && <p className="m-0 px-4 py-3 text-[12.5px] text-fg-3">{t(`没有内置角色。`)}</p>}
      </section>

      {agent && !isRole ? <section className={cn(surface, 'min-w-0 overflow-hidden')} aria-label={t(`${agent.name} 详情`)}>
        <header className="flex flex-wrap items-center gap-2.5 px-5 py-3.5 shadow-[inset_0_-1px_0_var(--line)]">
          <Bot size={18} className="shrink-0 text-brand" />
          <b className="min-w-0 max-w-full truncate text-[16px] font-semibold text-heading" title={agent.name}>{agent.name}</b>
          <StatusBadge status={agent.status} />
          {agent.agent?.enabled === false && <span className="rounded-full bg-danger-soft px-2 py-0.5 text-[11.5px] text-danger">{t(`已停用`)}</span>}
          <span className="flex-1" />
          <label className="flex items-center gap-1.5 whitespace-nowrap text-[12.5px] text-fg-3">
            <input type="checkbox" checked={agent.agent?.enabled !== false} onChange={(event) => void setAgentEnabled(agent.id, event.target.checked)} />{t("启用")}
          </label>
          <Button size="sm" variant="ghost" onClick={() => openEdit(agent)}><Pencil />{t("编辑")}</Button>
          <Button size="sm" variant={confirmDelete ? 'danger' : 'ghost'} onClick={() => void remove()}>{confirmDelete ? t("确认删除") : <><Trash2 />{t("删除")}</>}</Button>
        </header>
        <div role="tablist" aria-label={t(`${agent.name} 的页面`)} className="flex gap-1 overflow-x-auto scroll-contain px-4 shadow-[inset_0_-1px_0_var(--line)]">
          {TABS.map(([id, label, Icon]) => <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
            className={cn('my-1.5 flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[13px]', tab === id ? 'bg-selected font-medium text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}>
            <Icon size={14} />{label}
          </button>)}
        </div>
        <div className="min-w-0 p-5">
          {tab === 'chat' && <AgentChatTab agent={agent} username={username} />}
          {tab === 'identity' && <AgentIdentityTab agent={agent} />}
          {tab === 'skills' && <AgentSkillsTab apiBaseUrl={apiBaseUrl} agent={agent} onToast={onToast} />}
          {tab === 'channels' && <AgentChannelsTab apiBaseUrl={apiBaseUrl} agent={agent} onToast={onToast} />}
          {tab === 'heartbeat' && <AgentHeartbeatTab apiBaseUrl={apiBaseUrl} agent={agent} onToast={onToast} />}
          {tab === 'automations' && <AgentAutomationsTab agent={agent} onToast={onToast} />}
          {tab === 'computer' && <AgentComputerTab agent={agent} onToast={onToast} />}
          {tab === 'activity' && <AgentActivityTab apiBaseUrl={apiBaseUrl} agent={agent} />}
        </div>
      </section>
      : agent && isRole ? <section className={cn(surface, 'min-w-0 p-6')} aria-label={t(`${agent.name} 角色`)}>
        <h2 className="m-0 mb-1 flex items-center gap-2 text-[19px] font-semibold text-heading"><UserCog size={18} className="text-fg-3" />{agent.name}</h2>
        <p className="mb-4 mt-0 text-[13px] text-fg-3 [overflow-wrap:anywhere]">{agent.description || t("内置角色：一次性的任务模板，跑完即走，不常驻。")}</p>
        <dl className="m-0 grid gap-3 text-[13px]">
          {agent.model && <div><dt className="text-[12px] text-fg-3">{t(`模型`)}</dt><dd className="m-0 [overflow-wrap:anywhere]">{agent.model}</dd></div>}
          {agent.reasoning_effort && <div><dt className="text-[12px] text-fg-3">{t(`推理档位`)}</dt><dd className="m-0">{agent.reasoning_effort}</dd></div>}
          {agent.instructions && <div><dt className="text-[12px] text-fg-3">{t(`指令`)}</dt><dd className="m-0 whitespace-pre-wrap leading-[1.7] [overflow-wrap:anywhere]">{agent.instructions}</dd></div>}
        </dl>
        <p className="mb-0 mt-5 rounded-xl bg-sunken px-3.5 py-2.5 text-[12.5px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">
          {t("角色不能升级为常驻 Agent，也不参与心跳、渠道和自动化。要改它的指令或模型，去「设置 → 角色」。")}
        </p>
      </section>
      : <section className={cn(surface, 'grid min-w-0 place-items-center py-20 text-[13.5px] text-fg-3')}>
        {loading ? t("正在读取 Agents…") : t("选一个 Agent 看详情，或新建一个。")}
      </section>}
    </div>

    {(creating || editing) && <EditorDialog
      title={creating ? '新建常驻 Agent' : `编辑 ${agent?.name ?? 'Agent'}`}
      description={creating ? '名称使用小写字母、数字和连字符，创建后固定。' : '调整职责、模型、指令和工作目录。'}
      onClose={() => { setCreating(false); setEditing(false); }}
      onSubmit={(event) => { event.preventDefault(); void submit(); }}
      submitLabel={creating ? '创建 Agent' : '保存更改'}
      busy={busy} disabled={!connected} error={editorError}
    >{formBody}</EditorDialog>}
  </div></div>;
}