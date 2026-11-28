import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Blocks, CircleAlert, LoaderCircle, MessageSquare, Plus, Power, Settings2, SquareTerminal, Trash2 } from 'lucide-react';
import { Button } from '../ui/Button';
import { PageState } from '../ui/PageState';
import { cn } from '../ui/cn';
import { relativeTime } from '../services/api';
import { workbenchApi, type HistoryItem, type SessionSnapshot, type WorkbenchAgent } from '../services/workbenchApi';
import AgentChat from './workbench/AgentChat';
import AgentTerminal from './workbench/AgentTerminal';
import AgentSettings from './workbench/AgentSettings';
import AddAgentDialog from './workbench/AddAgentDialog';
import { surface } from './agents/shared';

const MODE_BADGE = localizeTable({ acp: 'ACP', terminal: '终端', command: '命令' } as const);
const readSelected = () => { try { return localStorage.getItem('atlas.workbench.selected') ?? ''; } catch { return ''; } };
const writeSelected = (value: string) => { try { localStorage.setItem('atlas.workbench.selected', value); } catch { /* storage unavailable */ } };

/**
 * 工作台：挂在 Atlas 主体外面的独立 agent（挂件）。每个挂件独立进程、独立文件夹、独立配置，
 * 不接 Atlas 的记忆和工具；主体的改动不会碰到它们。
 */
export default function WorkbenchPage({ apiBaseUrl, connected, onToast }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void }) {
  const api = useMemo(() => workbenchApi(apiBaseUrl), [apiBaseUrl]);
  const [agents, setAgents] = useState<WorkbenchAgent[]>([]);
  const [loading, setLoading] = useState(connected);
  const [loadError, setLoadError] = useState('');
  const [selected, setSelected] = useState(readSelected);
  const [adding, setAdding] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [running, setRunning] = useState<SessionSnapshot[]>([]);
  const [activeSession, setActiveSession] = useState<Record<string, string>>({});
  const [panel, setPanel] = useState<'chat' | 'shell'>('chat');
  const [starting, setStarting] = useState(false);
  /** Terminals stay mounted once opened so switching agents does not kill them. */
  const [openTerminals, setOpenTerminals] = useState<string[]>([]);

  const refresh = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try { setAgents((await api.agents()).agents); }
    catch (cause) { setLoadError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setLoading(false); }
  }, [api]);
  useEffect(() => { if (connected) void refresh(); }, [connected, refresh]);

  const agent = agents.find((item) => item.id === selected) ?? agents[0];
  useEffect(() => { if (agent && agent.id !== selected) setSelected(agent.id); }, [agent?.id]);
  useEffect(() => { if (selected) writeSelected(selected); setPanel('chat'); }, [selected]);

  const refreshSessions = useCallback(() => {
    if (!agent || agent.mode === 'terminal') { setHistory([]); setRunning([]); return; }
    void api.sessions(agent.id).then((data) => { setHistory(data.history); setRunning(data.running); }).catch(() => undefined);
  }, [api, agent?.id, agent?.mode]);
  useEffect(refreshSessions, [refreshSessions]);

  useEffect(() => {
    if (agent?.mode === 'terminal' && agent.enabled && !openTerminals.includes(agent.id)) setOpenTerminals((list) => list.concat([agent.id]));
  }, [agent?.id, agent?.mode, agent?.enabled, agent?.updated_at, openTerminals]);

  const sessionId = agent ? activeSession[agent.id] ?? running[0]?.id ?? history[0]?.id : undefined;

  const newSession = async () => {
    if (!agent) return;
    setStarting(true);
    try {
      const snap = await api.start(agent.id);
      setActiveSession((map) => Object.assign({}, map, { [agent.id]: snap.id }));
      setPanel('chat');
      refreshSessions(); void refresh();
    } catch (cause) { onToast((cause as Error).message); }
    finally { setStarting(false); }
  };

  const toggleEnabled = async () => {
    if (!agent) return;
    try { const next = await api.setEnabled(agent.id, !agent.enabled); setAgents((list) => list.map((item) => item.id === next.id ? next : item)); }
    catch (cause) { onToast((cause as Error).message); }
  };

  const removeSession = async (id: string) => {
    if (!agent) return;
    try {
      await api.deleteSession(agent.id, id);
      setActiveSession((map) => { const next = Object.assign({}, map); if (next[agent.id] === id) delete next[agent.id]; return next; });
      refreshSessions();
    } catch (cause) { onToast((cause as Error).message); }
  };

  const runningIds = new Set(running.map((item) => item.id));

  return <div className="screen page"><div className="page-inner flex h-full min-h-0 w-full flex-col">
    <header className="page-head">
      <div className="min-w-0 flex-1">
        <h1>{t(`工作台`)}</h1>
        <p>{t(`为独立运行的 Agent 管理会话、终端和工作目录。`)}</p>
      </div>
      <div className="btns"><Button variant="primary" disabled={!connected} onClick={() => setAdding(true)}><Plus size={15} />{t("添加挂件")}</Button></div>
    </header>

    {!connected && <PageState icon={Blocks} title={t("挂件服务尚未连接")}>{t(`连接 Atlas 后端后即可管理挂件。`)}</PageState>}
    {connected && loadError && <PageState icon={CircleAlert} title={t("暂时读不到挂件")} tone="error"
      action={<Button size="sm" variant="secondary" onClick={() => void refresh()}>{t(`重试`)}</Button>}>{loadError}</PageState>}
    {connected && !agent && (loading
      ? <PageState icon={LoaderCircle} title={t("正在读取挂件")} tone="loading" />
      : !loadError && <PageState icon={Blocks} title={t("工作台还没有挂件")}>{t(`可从 ACP 注册表安装挂件，或添加自己的命令。`)}</PageState>)}

    {connected && agent && <div className="page-split page-split-fill min-h-0 flex-1 [--page-rail:248px]">
      <aside className={cn(surface, 'flex min-h-0 flex-col overflow-hidden')}>
        <header className="flex items-center gap-2 px-3.5 pb-2 pt-3">
          <Blocks size={16} className="shrink-0 text-brand" />
          <h2 className="m-0 min-w-0 flex-1 truncate text-[13px] font-semibold text-heading">{t(`挂件`)}</h2>
          <span className="tabular-nums text-[11.5px] text-fg-3">{agents.length}</span>
        </header>
        <div className="min-h-0 flex-1 overflow-auto scroll-contain px-1.5 pb-2">
          {agents.map((item) => <button key={item.id} type="button" onClick={() => setSelected(item.id)}
            className={cn('pressable flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left', item.id === agent?.id ? 'bg-selected' : 'hover:bg-hover', !item.enabled && 'opacity-50')}>
            {item.icon ? <img src={item.icon} alt="" className="size-7 shrink-0 rounded-lg bg-raised p-0.5 ring-1 ring-line" /> : <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-brand-soft text-[12px] font-semibold text-brand">{item.name.slice(0, 1)}</span>}
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[13px] font-medium text-fg" title={item.name}>{item.name}</span>
              <span className="block truncate text-[11.5px] text-fg-3" title={item.description || item.command}>{item.description || item.command}</span>
            </span>
            <span className="shrink-0 rounded-md bg-sunken px-1 py-0.5 text-[10.5px] text-fg-3 ring-1 ring-line">{MODE_BADGE[item.mode]}</span>
            {item.running > 0 && <span className="size-1.5 shrink-0 rounded-full bg-ok" title={t(`${item.running} 个会话在运行`)} />}
          </button>)}
        </div>
      </aside>

      <section className={cn(surface, 'workbench-detail flex min-h-0 min-w-0 flex-col p-4')}>
          <header className="flex flex-wrap items-center gap-2 pb-3 shadow-[inset_0_-1px_0_var(--line)]">
            <div className="workbench-identity min-w-0">
              <h2 className="m-0 flex min-w-0 items-center gap-2 text-[15px] font-semibold text-heading">
                <span className="min-w-0 truncate" title={agent.name}>{agent.name}</span>
                <span className="shrink-0 rounded-md bg-brand-soft px-1.5 py-0.5 text-[11px] font-normal text-brand">{t(`独立 · 无记忆`)}</span>
              </h2>
              <p className="m-0 truncate font-mono text-[11.5px] text-fg-3" title={agent.workspace}>{agent.workspace}</p>
            </div>
            <div className="seg" role="group" aria-label={t("工作台面板")}>
              <button type="button" aria-pressed={panel === 'chat'} onClick={() => setPanel('chat')}><MessageSquare size={13} />{t("对话")}</button>
              <button type="button" aria-pressed={panel === 'shell'} onClick={() => setPanel('shell')} title={t("在它的工作目录、隔离环境里开 PowerShell：登录、装依赖、看文件")}><SquareTerminal size={13} />{t("隔离终端")}</button>
            </div>
            {agent.mode !== 'terminal' && sessionId && <Button variant="secondary" disabled={!agent.enabled || starting} onClick={() => void newSession()}>{t(`${starting ? <LoaderCircle className="animate-spin" /> : <Plus />}新会话`)}</Button>}
            <Button size="icon" variant="ghost" aria-label={agent.enabled ? '停用' : '启用'} title={agent.enabled ? '停用（结束它的所有会话）' : '启用'} onClick={() => void toggleEnabled()}><Power className={agent.enabled ? 'text-ok' : undefined} /></Button>
            <Button size="icon" variant="ghost" aria-label={t("设置")} onClick={() => setSettingsOpen(true)}><Settings2 /></Button>
          </header>

          <div className="relative min-h-0 flex-1 pt-3">
            {panel === 'shell' && <div className="absolute inset-0 pt-3"><AgentTerminal key={`shell-${agent.id}`} url={api.terminalUrl(agent.id, true)} label={t(`PowerShell · ${agent.name} 的隔离环境`)} active /></div>}
            {openTerminals.map((id) => <div key={id} className={cn('absolute inset-0 pt-3', (panel !== 'chat' || id !== agent.id) && 'invisible')}>
              <AgentTerminal url={api.terminalUrl(id)} label={t(`${agents.find((a) => a.id === id)?.name ?? id} 的终端界面`)} active={panel === 'chat' && id === agent.id} />
            </div>)}
            {panel === 'chat' && agent.mode === 'terminal' && !agent.enabled && <p className="m-0 text-[13px] text-fg-3">{t(`这个挂件已停用。`)}</p>}
            {panel === 'chat' && agent.mode !== 'terminal' && <div className="workbench-chat flex h-full min-h-0 gap-3">
              <div className="workbench-history flex shrink-0 flex-col overflow-hidden rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]">
                <p className="m-0 flex items-baseline gap-1.5 px-2.5 pb-1 pt-2.5 text-[11.5px] font-semibold text-fg-3">{t("会话")} <span className="tabular-nums font-normal">{history.length}</span></p>
                <div className="min-h-0 flex-1 overflow-auto scroll-contain px-1 pb-1">
                  {!history.length && <p className="m-0 px-1.5 py-1 text-[12px] text-fg-3">{t(`还没有会话，点「新会话」。`)}</p>}
                  {history.map((item) => <div key={item.id} className={cn('group flex items-center gap-1 rounded-lg px-2 py-1.5', item.id === sessionId ? 'bg-selected' : 'hover:bg-hover')}>
                    <button type="button" className="min-w-0 flex-1 text-left" onClick={() => setActiveSession((map) => Object.assign({}, map, { [agent.id]: item.id }))}>
                      <span className="flex min-w-0 items-center gap-1.5 text-[12.5px] text-fg"><span className="min-w-0 truncate" title={item.title}>{item.title}</span>{runningIds.has(item.id) && <span className="size-1.5 shrink-0 rounded-full bg-ok" title={t("正在运行")} />}</span>
                      <span className="block tabular-nums text-[11px] text-fg-3">{relativeTime(new Date(item.updated_at * 1000).toISOString())}</span>
                    </button>
                    <button type="button" aria-label={t("删除会话")} onClick={() => void removeSession(item.id)}
                      className="grid size-6 shrink-0 place-items-center rounded-lg text-fg-3 opacity-0 transition-opacity duration-150 ease-[var(--ease-out)] group-hover:opacity-100 group-focus-within:opacity-100 hover:text-danger"><Trash2 size={13} /></button>
                  </div>)}
                </div>
              </div>
              <div className="min-w-0 flex-1">
                {sessionId
                  ? <AgentChat key={`${agent.id}-${sessionId}`} api={api} agent={agent} sessionId={sessionId} onToast={onToast} onSessionsChanged={refreshSessions} />
                  : <div className="grid h-full place-items-center px-4 text-center text-[13px] text-fg-3"><div className="max-w-[400px]">
                      <p className="m-0 leading-[1.6] [overflow-wrap:anywhere]">{agent.description || t("一个独立的 agent。")}</p>
                      <Button className="mt-3" variant="secondary" disabled={!agent.enabled || starting} onClick={() => void newSession()}>{t(`${starting ? <LoaderCircle className="animate-spin" /> : <Plus />}开始第一个会话`)}</Button>
                    </div></div>}
              </div>
            </div>}
          </div>
      </section>
    </div>}

    <AddAgentDialog api={api} open={adding} onOpenChange={setAdding} onToast={onToast}
      onAdded={(next) => { setAgents((list) => list.filter((item) => item.id !== next.id).concat([next])); setSelected(next.id); }} />
    {agent && <AgentSettings api={api} agent={agent} open={settingsOpen} onOpenChange={setSettingsOpen} onToast={onToast}
      onChanged={(next) => { setAgents((list) => list.map((item) => item.id === next.id ? next : item)); setOpenTerminals((list) => list.filter((id) => id !== next.id)); refreshSessions(); }}
      onDeleted={() => { setOpenTerminals((list) => list.filter((id) => id !== agent.id)); setSelected(''); void refresh(); }} />}
  </div></div>;
}