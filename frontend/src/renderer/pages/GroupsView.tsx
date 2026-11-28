import { t } from '../services/i18n';
import { isSubmitEnter } from '../ui/inputModality';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { CircleAlert, LoaderCircle, Plus, RefreshCw, Send, Square, Trash2, Users, X } from 'lucide-react';
import { useAtlasStore } from '../store/useAtlasStore';
import { relativeTime } from '../services/api';
import type { GroupTimelineEntry } from '../services/persistentApi';
import { Button } from '../ui/Button';
import { PageState } from '../ui/PageState';
import { cn } from '../ui/cn';
import { field, SectionTitle, friendlyError, surface } from './agents/shared';

type TopicRouteDraft = { id: string; keywords: string; role: string; agentIds: string[]; priority: string; enabled: boolean };

const ACTOR_STYLE: Record<string, string> = {
  user: 'bg-brand-soft text-fg',
  agent: 'bg-sunken text-fg-2 ring-1 ring-line',
  system: 'bg-sunken text-fg-3',
};

/**
 * 群聊（W8 契约）：建群（选 persistent agent）/ timeline（actor 徽标）/ 输入触发 turn / stop。
 * 后端 W8 未挂载时路由 404：整个面板降级为「群聊服务未就绪」占位，不崩。
 */
export default function GroupsView({ onToast }: { onToast: (text: string) => void }) {
  const agents = useAtlasStore((state) => state.agents);
  const groups = useAtlasStore((state) => state.groups);
  const groupsAvailable = useAtlasStore((state) => state.groupsAvailable);
  const groupsLoading = useAtlasStore((state) => state.groupsLoading);
  const groupsError = useAtlasStore((state) => state.groupsError);
  const timelines = useAtlasStore((state) => state.groupTimelines);
  const busyMap = useAtlasStore((state) => state.groupBusy);
  const loadAgents = useAtlasStore((state) => state.loadAgents);
  const loadGroups = useAtlasStore((state) => state.loadGroups);
  const createGroup = useAtlasStore((state) => state.createGroup);
  const deleteGroup = useAtlasStore((state) => state.deleteGroup);
  const sendGroupTurn = useAtlasStore((state) => state.sendGroupTurn);
  const loadGroupTimeline = useAtlasStore((state) => state.loadGroupTimeline);
  const stopGroup = useAtlasStore((state) => state.stopGroup);
  const updateGroup = useAtlasStore((state) => state.updateGroup);

  const [selected, setSelected] = useState('');
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState('');
  const [members, setMembers] = useState<string[]>([]);
  const [input, setInput] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [routeEditor, setRouteEditor] = useState(false);
  const [topicRoutes, setTopicRoutes] = useState<TopicRouteDraft[]>([]);
  const [defaultRoute, setDefaultRoute] = useState<string[]>([]);
  const [routeFallback, setRouteFallback] = useState<'broadcast' | 'default'>('broadcast');

  useEffect(() => { void loadAgents(); void loadGroups(); }, [loadAgents, loadGroups]);

  const persistent = useMemo(() => agents.filter((agent) => agent.kind === 'persistent'), [agents]);
  const group = groups.find((item) => item.id === selected);
  const timeline = timelines[selected] ?? [];
  const busy = Boolean(busyMap[selected]);

  useEffect(() => {
    setTopicRoutes((group?.topic_routes ?? []).map((route) => ({
      id: route.id, keywords: route.keywords.join(', '), role: route.role ?? '',
      agentIds: route.agent_ids, priority: String(route.priority), enabled: route.enabled,
    })));
    setDefaultRoute(group?.default_route ?? []);
    setRouteFallback(group?.route_fallback ?? 'broadcast');
  }, [selected, groups]);

  useEffect(() => {
    if (selected || !groups.length) return;
    setSelected(groups[0].id);
  }, [groups, selected]);
  useEffect(() => setConfirmDelete(false), [selected]);

  // turn 是异步编排，轮询 timeline 让其它成员的回合一点点显出来；404 时不打扰。
  useEffect(() => {
    if (!selected || groupsAvailable === false) return;
    void loadGroupTimeline(selected);
    const timer = window.setInterval(() => void loadGroupTimeline(selected), 5000);
    return () => window.clearInterval(timer);
  }, [selected, groupsAvailable, loadGroupTimeline]);

  const agentName = useCallback((id: string) => agents.find((agent) => agent.id === id)?.name ?? id, [agents]);

  const submit = async () => {
    const text = input.trim();
    if (!text || !selected || busy) return;
    setInput('');
    if (!await sendGroupTurn(selected, text)) onToast(friendlyError(useAtlasStore.getState().groupsError || t("这条没有发出去")));
  };

  const create = async () => {
    if (!name.trim() || !members.length) return;
    if (await createGroup(name.trim(), members)) {
      setName(''); setMembers([]); setCreating(false);
      onToast(t("群聊已创建"));
    }
  };

  const saveRoutes = async () => {
    if (!group) return;
    const invalid = topicRoutes.some((route) => (!route.keywords.split(',').map((value) => value.trim()).filter(Boolean).length && !route.role.trim()) || !route.agentIds.length);
    if (invalid) { onToast(t("每条话题规则都要设置关键词或角色，并选择至少一个 Agent")); return; }
    const saved = await updateGroup(group.id, {
      topic_routes: topicRoutes.map((route) => ({
        id: route.id,
        keywords: route.keywords.split(',').map((value) => value.trim()).filter(Boolean),
        role: route.role.trim(), agent_ids: route.agentIds,
        priority: Number(route.priority) || 0, enabled: route.enabled,
      })),
      default_route: defaultRoute,
      route_fallback: routeFallback,
    });
    if (saved) { setRouteEditor(false); onToast(t("群组路由规则已保存")); }
    else onToast(friendlyError(useAtlasStore.getState().groupsError || t("保存群组路由失败")));
  };

  const toggleTargets = (current: string[], agentId: string) => current.includes(agentId)
    ? current.filter((id) => id !== agentId) : current.concat([agentId]);
  const memberNames = (group?.members ?? []).map((member) => agentName(member.agent_id)).join('、');

  if (groupsAvailable === false) return <div className="screen page"><div className="page-inner">
    <header className="page-head"><div><h1>{t(`群聊`)}</h1><p>{t(`把几个 Agent 拉进同一个房间，@谁谁说话。`)}</p></div></header>
    <PageState icon={Users} title={t("群聊服务未就绪")}>{t(`后端启用群聊服务后，可以在这里创建房间。`)}</PageState>
  </div></div>;

  return <div className="screen page"><div className="page-inner flex h-full min-h-0 w-full flex-col">
    <header className="page-head">
      <div className="min-w-0 flex-1"><h1>{t(`群聊`)}</h1><p>{t(`邀请常驻 Agent 加入房间，或用 @ 指定谁来回复。`)}</p></div>
      <div className="btns"><Button variant="primary" onClick={() => setCreating(true)}><Plus size={15} />{t("新建群聊")}</Button></div>
    </header>

    {!groups.length && !creating && (groupsLoading || groupsAvailable === null
      ? <PageState icon={LoaderCircle} title={t("正在读取群聊")} tone="loading" />
      : groupsError ? <PageState icon={CircleAlert} title={t("暂时读不到群聊")} tone="error"
          action={<Button size="sm" variant="secondary" onClick={() => void loadGroups()}>{t(`重试`)}</Button>}>{friendlyError(groupsError)}</PageState>
        : <PageState icon={Users} title={t("还没有群聊")}>{t(`创建群聊后，可以邀请常驻 Agent 一起讨论。`)}</PageState>)}

    {Boolean(groups.length || creating) && <div className={cn('min-h-0 flex-1', groups.length ? 'page-split page-split-fill [--page-rail:244px]' : 'flex flex-col')}>
      {groups.length > 0 && <aside className={cn(surface, 'flex min-h-0 flex-col overflow-hidden')}>
        <header className="flex items-center gap-2 px-3.5 pb-2 pt-3">
          <Users size={15} className="shrink-0 text-brand" />
          <h2 className="m-0 min-w-0 flex-1 truncate text-[13px] font-semibold text-heading">{t(`群聊`)}</h2>
          <span className="tabular-nums text-[11.5px] text-fg-3">{groups.length}</span>
          <Button size="icon-sm" variant="ghost" aria-label={t("新建群聊")} onClick={() => setCreating(true)}><Plus /></Button>
        </header>
        <div className="min-h-0 flex-1 overflow-auto scroll-contain px-1.5 pb-2">
          {groups.map((item) => <button key={item.id} type="button" aria-current={item.id === selected}
            onClick={() => setSelected(item.id)}
            className={cn('pressable flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-[13px]', item.id === selected ? 'bg-selected text-fg' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
            <Users size={14} className="shrink-0 text-fg-3" />
            <span className="min-w-0 flex-1 truncate" title={item.name}>{item.name}</span>
            <span className="shrink-0 tabular-nums text-[11px] text-fg-3">{(item.members ?? []).length}</span>
          </button>)}
          {!groups.length && !groupsLoading && (groupsAvailable === null
            ? <p className="m-0 px-2.5 py-1 text-[12.5px] leading-[1.6] text-fg-3">{t(`正在读取…`)}</p>
            : <div className="mt-1 rounded-xl bg-sunken px-3 py-4 text-center ring-1 ring-line">
                <Users size={18} className="mx-auto mb-2 text-fg-3" />
                <b className="block text-[13px] font-medium text-fg">{t(`还没有群聊`)}</b>
                <p className="mx-auto mb-2 mt-1 text-[11.5px] leading-[1.5] text-fg-3">{t(`建一个房间，把常驻 Agent 拉进来。`)}</p>

              </div>)}
        </div>
        {groupsError && <p role="alert" className="m-2 mt-0 rounded-lg bg-danger-soft px-2.5 py-1.5 text-[12px] text-danger [overflow-wrap:anywhere]">{friendlyError(groupsError)}</p>}
      </aside>}

      <section className={cn(surface, 'flex min-w-0 flex-1 flex-col overflow-hidden')}>
        {creating && <div className="border-b border-line px-4 py-3.5">
          <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); void create(); }}>
            <div className="flex items-center justify-between gap-2">
              <h3 className="m-0 text-[14px] font-semibold text-heading">{t(`新建群聊`)}</h3>
              <Button size="icon-sm" variant="ghost" aria-label={t("取消新建")} onClick={() => setCreating(false)}><X /></Button>
            </div>
            <label className="grid max-w-[360px] gap-1 text-[12.5px] text-fg-2">{t("群名称")}
              <input autoFocus required value={name} onChange={(event) => setName(event.target.value)} placeholder={t("比如：项目评审室")} className={field} />
            </label>
            <div className="text-[12.5px] text-fg-2">{t("成员（选 persistent Agent）")}
              <div className="mt-1.5 flex flex-wrap gap-1.5">
                {persistent.map((agent) => {
                  const on = members.includes(agent.id);
                  return <button key={agent.id} type="button" aria-pressed={on}
                    onClick={() => setMembers((current) => on ? current.filter((id) => id !== agent.id) : current.concat([agent.id]))}
                    className={cn('pressable rounded-lg px-2.5 py-1 text-[12.5px] ring-1', on ? 'bg-selected font-medium text-fg ring-line-strong' : 'bg-sunken text-fg-3 ring-line hover:text-fg')}>
                    {agent.name}
                  </button>;
                })}
                {!persistent.length && <span className="text-[12.5px] text-fg-3">{t(`还没有 persistent Agent，先去 Agents 页创建。`)}</span>}
              </div>
            </div>
            <div className="flex gap-2">
              <Button type="submit" variant="secondary" disabled={!name.trim() || members.length < 1}>{t(`创建`)}</Button>
              <Button variant="ghost" onClick={() => setCreating(false)}>{t(`取消`)}</Button>
            </div>
          </form>
        </div>}

        {group ? <>
          <header className="flex min-w-0 flex-wrap items-center gap-2 px-4 py-2.5 shadow-[inset_0_-1px_0_var(--line)]">
            <Users size={15} className="shrink-0 text-fg-3" />
            <b className="min-w-0 max-w-[40%] truncate text-[13.5px] font-medium text-fg" title={group.name}>{group.name}</b>
            <span className="min-w-0 flex-1 truncate text-[12px] text-fg-3" title={memberNames}>{memberNames}</span>
            <Button size="sm" variant={routeEditor ? 'secondary' : 'ghost'} aria-expanded={routeEditor} onClick={() => setRouteEditor((value) => !value)}>{t(`话题路由`)}</Button>
            <Button size="sm" variant="ghost" disabled={busy} aria-label={t("停止群聊回合")} onClick={() => void stopGroup(group.id).then(() => onToast(t("已请求停止")))}><Square />{t("停止")}</Button>
            <Button size="icon-sm" variant="ghost" aria-label={t("刷新时间线")} onClick={() => void loadGroupTimeline(group.id)}><RefreshCw /></Button>
            <Button size="icon-sm" variant={confirmDelete ? 'danger' : 'ghost'} aria-label={t("解散群聊")}
              onClick={() => { if (!confirmDelete) { setConfirmDelete(true); return; } void deleteGroup(group.id); setSelected(''); onToast(t("群聊已解散")); }}>
              <Trash2 />
            </Button>
          </header>
          {routeEditor && <section className="max-h-[38vh] shrink-0 overflow-auto scroll-contain border-b border-line px-4 py-3" aria-label={t("群组话题路由设置")}>
            <div className="rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]">
              <div className="mb-2 flex items-center justify-between gap-2">
                <SectionTitle hint={t("按关键词或角色把消息分给特定成员")}>{t(`群组路由规则`)}</SectionTitle>
                <Button size="sm" variant="ghost" onClick={() => setTopicRoutes((current) => current.concat([{ id: `topic-${Date.now().toString(36)}`, keywords: '', role: '', agentIds: [], priority: '0', enabled: true }]))}><Plus />{t("添加规则")}</Button>
              </div>
              <div className="mb-3 rounded-lg bg-raised p-2.5 ring-1 ring-line">
                <div className="mb-1 text-[11.5px] text-fg-3">{t(`未命中规则时的默认 Agent（留空则广播给全员）`)}</div>
                <div className="flex flex-wrap gap-1">{group.members?.map((member) => <button key={member.agent_id} type="button" aria-pressed={defaultRoute.includes(member.agent_id)} onClick={() => setDefaultRoute((current) => toggleTargets(current, member.agent_id))}
                  className={cn('pressable rounded-md px-2 py-1 text-[11.5px] ring-1', defaultRoute.includes(member.agent_id) ? 'bg-selected font-medium text-fg ring-line-strong' : 'bg-sunken text-fg-3 ring-line')}>{agentName(member.agent_id)}</button>)}</div>
                <label className="mt-2 flex flex-wrap items-center gap-2 text-[11.5px] text-fg-2">{t("规则优先级冲突时")}
                  <select className={cn(field, 'h-8 w-auto px-2 text-[12px]')} value={routeFallback} onChange={(event) => setRouteFallback(event.target.value as 'broadcast' | 'default')}><option value="broadcast">{t(`广播给所有成员`)}</option><option value="default">{t(`使用默认 Agent`)}</option></select>
                </label>
              </div>
              {!topicRoutes.length && <p className="m-0 text-[12px] text-fg-3">{t(`还没有话题规则。显式 @成员仍会优先路由。`)}</p>}
              <div className="grid gap-2">{topicRoutes.map((route, index) => <div key={route.id} className="rounded-lg bg-raised p-2.5 ring-1 ring-line">
                <div className="mb-2 grid grid-cols-[minmax(180px,1fr)_minmax(120px,0.7fr)_100px_auto_auto] gap-2">
                  <label className="grid gap-1 text-[10.5px] text-fg-3">{t("话题关键词（逗号分隔）")}<input className={cn(field, 'h-8 px-2 text-[12px]')} value={route.keywords} onChange={(event) => setTopicRoutes((current) => current.map((item, i) => i === index ? Object.assign({}, item, { keywords: event.target.value }) : item))} placeholder={t("部署, 发布")} /></label>
                  <label className="grid gap-1 text-[10.5px] text-fg-3">{t("角色（可选）")}<input className={cn(field, 'h-8 px-2 text-[12px]')} value={route.role} onChange={(event) => setTopicRoutes((current) => current.map((item, i) => i === index ? Object.assign({}, item, { role: event.target.value }) : item))} placeholder="ops" /></label>
                  <label className="grid gap-1 text-[10.5px] text-fg-3">{t("优先级")}<input className={cn(field, 'h-8 px-2 text-[12px] tabular-nums')} type="number" step={1} value={route.priority} onChange={(event) => setTopicRoutes((current) => current.map((item, i) => i === index ? Object.assign({}, item, { priority: event.target.value }) : item))} /></label>
                  <label className="flex items-center gap-1 text-[11px] text-fg-2"><input type="checkbox" checked={route.enabled} onChange={(event) => setTopicRoutes((current) => current.map((item, i) => i === index ? Object.assign({}, item, { enabled: event.target.checked }) : item))} />{t("启用")}</label>
                  <button type="button" className="pressable self-end rounded-lg px-2 py-1 text-danger hover:bg-hover" aria-label={t(`删除路由规则 ${route.id}`)} onClick={() => setTopicRoutes((current) => current.filter((_, i) => i !== index))}><Trash2 size={14} /></button>
                </div>
                <div className="flex flex-wrap gap-1">{group.members?.map((member) => <button key={member.agent_id} type="button" aria-pressed={route.agentIds.includes(member.agent_id)} onClick={() => setTopicRoutes((current) => current.map((item, i) => i === index ? Object.assign({}, item, { agentIds: toggleTargets(item.agentIds, member.agent_id) }) : item))}
                  className={cn('pressable rounded-md px-2 py-1 text-[11.5px] ring-1', route.agentIds.includes(member.agent_id) ? 'bg-selected font-medium text-fg ring-line-strong' : 'bg-sunken text-fg-3 ring-line')}>{agentName(member.agent_id)}</button>)}</div>
              </div>)}</div>
              <div className="mt-3 flex justify-end gap-2"><Button size="sm" variant="ghost" onClick={() => setRouteEditor(false)}>{t(`取消`)}</Button><Button size="sm" variant="secondary" onClick={() => void saveRoutes()}>{t(`保存路由`)}</Button></div>
            </div>
          </section>}
          <div className="min-h-0 flex-1 overflow-auto scroll-contain px-5 py-4" aria-label={t("群聊时间线")}>
            <div className="mx-auto grid w-[min(720px,100%)] gap-3">
              {timeline.map((entry, index) => <GroupBubble key={entry.id ?? index} entry={entry} agentName={agentName} />)}
              {!timeline.length && <div className="empty py-16"><Users size={22} /><b>{t(`还没有消息`)}</b>{t("在下面说一句，成员们会按顺序轮流接话。")}</div>}
            </div>
          </div>
          <div className="border-t border-line px-4 py-3">
            <div className="mx-auto flex w-[min(720px,100%)] items-end gap-2 rounded-xl bg-raised p-2 shadow-[inset_0_1px_0_var(--surface-edge)] ring-1 ring-line">
              <textarea aria-label={t("群聊消息")} rows={1} value={input} disabled={busy}
                onChange={(event) => setInput(event.target.value)}
                onKeyDown={(event) => { if (isSubmitEnter(event) && !event.shiftKey) { event.preventDefault(); void submit(); } }}
                placeholder={busy ? '成员们正在接话…' : '说一句，或 @某个成员点名它（Shift+Enter 换行）'}
                className="h-auto max-h-32 min-h-[38px] min-w-0 flex-1 resize-none bg-transparent px-1.5 py-1 text-[13.5px] leading-[1.55] text-fg outline-none placeholder:text-fg-2 disabled:opacity-60" />
              <Button size="icon" variant="secondary" className="text-brand" aria-label={t("发送")} disabled={!input.trim() || busy} onClick={() => void submit()}>
                {busy ? <LoaderCircle className="spin" /> : <Send />}
              </Button>
            </div>
          </div>
        </> : null}
      </section>
    </div>}
  </div></div>;
}

function GroupBubble({ entry, agentName }: { entry: GroupTimelineEntry; agentName: (id: string) => string }) {
  const kind = String(entry.actor_kind ?? 'agent');
  const who = kind === 'user' ? '我' : agentName(String(entry.actor ?? entry.actor_id ?? '?'));
  const at = entry.at ? relativeTime(entry.at) : '';
  const text = String(entry.text ?? entry.content ?? '');
  if (kind === 'system') return <div className="mx-auto w-fit max-w-full rounded-full bg-sunken px-3 py-1 text-center text-[12px] text-fg-3 ring-1 ring-line [overflow-wrap:anywhere]">{text}</div>;
  return <div className={cn('flex min-w-0 gap-2.5', kind === 'user' && 'flex-row-reverse')}>
    <span className={cn('mt-0.5 grid h-7 shrink-0 place-items-center rounded-full px-2 text-[11.5px] font-medium ring-1 ring-line', ACTOR_STYLE[kind] ?? ACTOR_STYLE.agent)} title={who}>{who.slice(0, 2)}</span>
    <div className={cn('min-w-0 max-w-[76%]', kind === 'user' && 'text-right')}>
      <div className="mb-0.5 truncate text-[11.5px] text-fg-3" title={who}>{who}{at && ` · ${at}`}</div>
      <div className={cn('inline-block max-w-full whitespace-pre-wrap rounded-xl px-3.5 py-2 text-left text-[13.5px] leading-[1.6] text-fg ring-1 ring-line [overflow-wrap:anywhere]', kind === 'user' ? 'bg-brand-soft' : 'bg-sunken')}>{text}</div>
    </div>
  </div>;
}