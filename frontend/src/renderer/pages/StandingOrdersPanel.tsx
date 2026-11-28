import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { Plus, ScrollText } from 'lucide-react';
import { api } from '../services/api';
import { Button } from '../ui/Button';
import { useAtlasStore } from '../store/useAtlasStore';

type Order = { id: string; name: string; owner_agent_id: string; enabled: boolean; instruction: string; scope: { kind: 'all' | 'workspace'; workspace?: string }; trigger: { keywords: string[] } };
type Audit = { triggered_at: string; conversation_workspace: string; matched_keywords: string[] };

export default function StandingOrdersPanel({ apiBaseUrl, connected, onToast }: { apiBaseUrl: string; connected: boolean; onToast: (message: string) => void }) {
  const agents = useAtlasStore((state) => state.agents).filter((agent) => agent.kind === 'persistent');
  const [items, setItems] = useState<Order[]>([]);
  const [query, setQuery] = useState('');
  const [editing, setEditing] = useState<Order | null>(null);
  const [audit, setAudit] = useState<Record<string, Audit[]>>({});
  const patchEditing = (patch: Partial<Order>) => setEditing((current) => current ? Object.assign({}, current, patch) : current);
  const refresh = () => void api<{ items: Order[] }>(apiBaseUrl, `/api/standing-orders?q=${encodeURIComponent(query)}`).then((result) => setItems(result.items)).catch((error) => onToast(error instanceof Error ? error.message : t("读取常驻指令失败")));
  useEffect(refresh, [apiBaseUrl, query]);
  const save = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault(); if (!editing) return;
    try {
      const payload: Omit<Order, 'id'> = {
        name: editing.name,
        owner_agent_id: editing.owner_agent_id,
        enabled: editing.enabled,
        instruction: editing.instruction,
        scope: editing.scope,
        trigger: editing.trigger,
      };
      const saved = editing.id ? await api<Order>(apiBaseUrl, `/api/standing-orders/${editing.id}`, { method: 'PATCH', json: payload }) : await api<Order>(apiBaseUrl, '/api/standing-orders', { method: 'POST', json: payload });
      setItems((current) => editing.id ? current.map((item) => item.id === saved.id ? saved : item) : [saved].concat(current)); setEditing(null); onToast(t("常驻指令已保存"));
    } catch (error) { onToast(error instanceof Error ? error.message : t("保存失败")); }
  };
  const remove = async (item: Order) => {
    if (!window.confirm(t(`删除常驻指令“${item.name}”？历史触发审计会保留。`))) return;
    try { await api(apiBaseUrl, `/api/standing-orders/${item.id}`, { method: 'DELETE' }); setItems((current) => current.filter((row) => row.id !== item.id)); onToast(t("常驻指令已删除")); }
    catch (error) { onToast(error instanceof Error ? error.message : t("删除失败")); }
  };
  const toggle = async (item: Order) => {
    try { const saved = await api<Order>(apiBaseUrl, `/api/standing-orders/${item.id}`, { method: 'PATCH', json: Object.assign({}, item, { enabled: !item.enabled }) }); setItems((current) => current.map((row) => row.id === saved.id ? saved : row)); }
    catch (error) { onToast(error instanceof Error ? error.message : t("更新失败")); }
  };
  const showAudit = async (item: Order) => {
    try { const result = await api<{ items: Audit[] }>(apiBaseUrl, `/api/standing-orders/${item.id}/audit`); setAudit((current) => Object.assign({}, current, { [item.id]: result.items })); }
    catch (error) { onToast(error instanceof Error ? error.message : t("读取审计失败")); }
  };
  return <section className="grid gap-3">
    <div className="flex flex-wrap items-center gap-2"><div className="min-w-0 flex-1"><h2 className="m-0 text-[15px] font-semibold text-heading">{t(`常驻指令`)}</h2><p className="mb-0 mt-1 text-[11.5px] leading-relaxed text-fg-3">{t(`默认 Atlas 和持久 Agent 都可使用；只在匹配的对话回合注入，不会按时间重复执行，也不触发心跳。`)}</p></div><input aria-label={t("搜索常驻指令")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索名称、内容、Agent…")} className="h-9 min-w-[200px] rounded-lg bg-sunken px-3 text-[12.5px] text-fg ring-1 ring-line outline-none placeholder:text-fg-3 focus:ring-brand" /><Button variant={editing ? 'secondary' : 'primary'} disabled={!connected} onClick={() => setEditing({ id: '', name: '', owner_agent_id: 'atlas', enabled: true, instruction: '', scope: { kind: 'all' }, trigger: { keywords: [] } })}><Plus size={14} />{t("新建常驻指令")}</Button></div>
    {editing && <form onSubmit={(event) => void save(event)} className="card form">
      <div className="grid gap-3 sm:grid-cols-2"><label>{t("名称")}<input required value={editing.name} onChange={(event) => patchEditing({ name: event.target.value })} /></label>
        <label>{t("所属 Agent")}<select required value={editing.owner_agent_id} onChange={(event) => patchEditing({ owner_agent_id: event.target.value })}><option value="atlas">{t(`默认 Atlas（普通对话）`)}</option>{agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label></div>
      <label>{t("指令内容")}<textarea required maxLength={8000} rows={5} value={editing.instruction} onChange={(event) => patchEditing({ instruction: event.target.value })} /></label>
      <div className="grid gap-3 sm:grid-cols-3"><label>{t("适用范围")}<select value={editing.scope.kind} onChange={(event) => patchEditing({ scope: Object.assign({}, editing.scope, { kind: event.target.value as 'all' | 'workspace' }) })}><option value="all">{t(`该 Agent 的所有工作区`)}</option><option value="workspace">{t(`指定工作区`)}</option></select></label>
        {editing.scope.kind === 'workspace' && <label>{t("工作区路径")}<input required value={editing.scope.workspace ?? ''} onChange={(event) => patchEditing({ scope: Object.assign({}, editing.scope, { workspace: event.target.value }) })} /></label>}
        <label>{t("触发关键词（逗号分隔，留空表示每个 turn）")}<input value={editing.trigger.keywords.join(', ')} onChange={(event) => patchEditing({ trigger: { keywords: event.target.value.split(',').map((word) => word.trim()).filter(Boolean).slice(0, 32) } })} /></label></div>
      <label className="flex items-center gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={editing.enabled} onChange={(event) => patchEditing({ enabled: event.target.checked })} />{t("启用")}</label>
      <div className="flex justify-end gap-1.5"><Button variant="ghost" onClick={() => setEditing(null)}>{t(`取消`)}</Button><Button variant="primary" type="submit">{t(`保存`)}</Button></div>
    </form>}
    {items.length > 0 && <div className="list">
      {items.map((item) => <article key={item.id} className="grid gap-2 border-b border-line px-4 py-3 last:border-0">
        <div className="flex flex-wrap items-center gap-2"><b className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={item.name}>{item.name}</b><span className="text-[11px] tabular-nums text-fg-3">{item.owner_agent_id === 'atlas' ? t("默认 Atlas（普通对话）") : agents.find((agent) => agent.id === item.owner_agent_id)?.name ?? item.owner_agent_id} · {item.enabled ? t("启用") : t("已暂停")}</span>
          <Button variant="ghost" onClick={() => void toggle(item)}>{item.enabled ? t("暂停") : t("恢复")}</Button><Button variant="ghost" onClick={() => setEditing(item)}>{t(`编辑`)}</Button><Button variant="ghost" onClick={() => void showAudit(item)}>{t(`最近触发`)}</Button><Button variant="ghost" onClick={() => void remove(item)}>{t(`删除`)}</Button></div>
        <p className="m-0 whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{item.instruction}</p>
        <p className="m-0 text-[11px] text-fg-3">{item.scope.kind === 'workspace' ? t(`工作区：${item.scope.workspace}`) : t("所有工作区")} · {item.trigger.keywords.length ? t(`关键词：${item.trigger.keywords.join('、')}`) : t("每个 turn 匹配")}</p>
        {audit[item.id] && <div className="border-t border-line pt-2 text-[11px] text-fg-3">{audit[item.id].length ? audit[item.id].map((entry, index) => <p key={`${entry.triggered_at}-${index}`} className="m-0 tabular-nums">{new Date(entry.triggered_at).toLocaleString()} · {entry.conversation_workspace || t("无工作区")}{entry.matched_keywords.length ? t(` · 命中：${entry.matched_keywords.join('、')}`) : ''}</p>) : <p className="m-0">{t(`暂无触发记录`)}</p>}</div>}
      </article>)}
    </div>}
    {!items.length && <div className="list"><div className="empty"><ScrollText size={22} /><b>{query ? t("没有匹配的常驻指令") : t("还没有常驻指令")}</b>{query ? t("换个关键词再搜。") : t("把每次都要遵守的要求写成一条，匹配到对话时自动注入。")}{!query && <div className="mt-3"><Button disabled={!connected} onClick={() => setEditing({ id: '', name: '', owner_agent_id: 'atlas', enabled: true, instruction: '', scope: { kind: 'all' }, trigger: { keywords: [] } })}><Plus size={14} />{t("新建常驻指令")}</Button></div>}</div></div>}
  </section>;
}