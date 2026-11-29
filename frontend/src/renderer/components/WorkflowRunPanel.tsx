import { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, CheckCircle2, ChevronDown, Circle, LoaderCircle, MessageSquareText, PauseCircle, PlayCircle, RotateCcw, Square, XCircle } from 'lucide-react';
import { t } from '../services/i18n';
import { api } from '../services/api';

/**
 * Run panel for one durable dynamic workflow.
 *
 * ZCode renders a vertical run spine with per-node status, the four static
 * graphs (sites / causality / control flow / hand-off) and resume/interrupt
 * controls. Atlas's journal already exposes every fact; this panel is the
 * missing presentation and recovery entry point.
 */

export type WorkflowRunNode = {
  id: string;
  title?: string;
  goal?: string;
  status: string;
  attempts?: number;
  error?: string | null;
  phase?: string | null;
  site_id?: string;
  collection_id?: string | null;
  metadata?: Record<string, unknown> | null;
};

export type WorkflowTranscriptMessage = {
  role: string;
  content: string;
  timestamp?: string | null;
  message_id?: string | number | null;
  epilogue_start?: number | null;
};

export type WorkflowNodeTranscript = {
  workflow_id: string;
  node_id: string;
  session_id: string | null;
  messages: WorkflowTranscriptMessage[];
  output?: string | null;
  available?: boolean;
  reason?: string;
  truncated?: boolean;
};

export function nodeSessionId(node: WorkflowRunNode): string {
  const value = node.metadata && typeof node.metadata === 'object' ? node.metadata.session_id : '';
  return typeof value === 'string' ? value : '';
}

/** Split a subagent message into the ask body and the engine epilogue fold. */
export function splitWorkflowEpilogue(message: WorkflowTranscriptMessage): { body: string; epilogue: string } {
  const text = message.content ?? '';
  const offset = typeof message.epilogue_start === 'number' ? message.epilogue_start : -1;
  if (offset < 0 || offset >= text.length) return { body: text, epilogue: '' };
  const epilogue = text.slice(offset).replace(/^\s*---\s*\n?/, '');
  return { body: text.slice(0, offset), epilogue };
}

export type WorkflowGraphAnalysis = {
  sites?: { sites?: Array<{ id: string; node_id: string; phase: string; status: string }>; phases?: Array<{ id: string; title: string; sites: string[] }> };
  causality?: { edges?: Array<{ from: string; to: string; kind: string; cross_phase?: boolean }> };
  controlFlow?: { collections?: Array<{ collection_id: string; frontier: number; frontier_target: number; members: string[] }>; phases?: Array<{ id: string; title: string; nodes: string[] }>; terminal_nodes?: string[] };
  handOff?: { edges?: Array<{ from: string; to: string; subtask_id?: string | null }> };
};

export type WorkflowRunSnapshot = {
  workflow_id: string;
  status: string;
  graph?: { goal?: string; nodes?: WorkflowRunNode[]; kind?: string };
  node_commits?: Record<string, unknown>;
  events?: Array<{ sequence?: number; timestamp?: string; type?: string; node_id?: string; message?: string }>;
  analysis?: WorkflowGraphAnalysis;
};

const TERMINAL = new Set(['completed', 'failed', 'cancelled', 'stopped', 'skipped']);

export function nodeVisual(status: string): { icon: 'done' | 'failed' | 'active' | 'cancelled' | 'pending'; className: string; label: string } {
  switch (status) {
    case 'completed':
      return { icon: 'done', className: 'text-success', label: t('已完成') };
    case 'failed':
      return { icon: 'failed', className: 'text-danger', label: t('失败') };
    case 'active':
    case 'running':
      return { icon: 'active', className: 'text-brand', label: t('运行中') };
    case 'cancelled':
    case 'skipped':
      return { icon: 'cancelled', className: 'text-fg-3', label: t('已跳过') };
    default:
      return { icon: 'pending', className: 'text-fg-3', label: t('等待中') };
  }
}

export function buildRunSpine(run: WorkflowRunSnapshot): Array<WorkflowRunNode & { committed: boolean; visual: ReturnType<typeof nodeVisual> }> {
  const nodes = Array.isArray(run.graph?.nodes) ? run.graph!.nodes! : [];
  const commits = run.node_commits && typeof run.node_commits === 'object' ? run.node_commits : {};
  return nodes.map((node) => ({
    ...node,
    committed: Object.prototype.hasOwnProperty.call(commits, node.id),
    visual: nodeVisual(node.status),
  }));
}

export function canResume(status: string): boolean {
  return status === 'paused' || status === 'stopped';
}

export function canPause(status: string): boolean {
  return status === 'running';
}

export function canCancel(status: string): boolean {
  return !TERMINAL.has(status);
}

function NodeIcon({ visual }: { visual: ReturnType<typeof nodeVisual> }) {
  if (visual.icon === 'done') return <CheckCircle2 size={14} className="text-success" />;
  if (visual.icon === 'failed') return <XCircle size={14} className="text-danger" />;
  if (visual.icon === 'active') return <LoaderCircle size={14} className="animate-spin text-brand" />;
  if (visual.icon === 'cancelled') return <Circle size={14} className="text-fg-3" />;
  return <Circle size={14} className="text-fg-3" />;
}

export default function WorkflowRunPanel({ apiBaseUrl, workflowId, onToast }: {
  apiBaseUrl: string;
  workflowId: string;
  onToast?: (message: string) => void;
}) {
  const [run, setRun] = useState<WorkflowRunSnapshot | null>(null);
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [eventTail, setEventTail] = useState(0);
  const [openTranscript, setOpenTranscript] = useState('');
  const [transcripts, setTranscripts] = useState<Record<string, WorkflowNodeTranscript>>({});
  const [transcriptBusy, setTranscriptBusy] = useState('');

  const refresh = useCallback(async () => {
    try {
      const snapshot = await api<WorkflowRunSnapshot>(apiBaseUrl, `/api/workflows/runs/${encodeURIComponent(workflowId)}`);
      let analysis: WorkflowGraphAnalysis | undefined;
      try {
        analysis = await api<WorkflowGraphAnalysis>(apiBaseUrl, `/api/workflows/runs/${encodeURIComponent(workflowId)}/analysis`);
      } catch {
        analysis = undefined;
      }
      setRun({ ...snapshot, analysis });
      setPhase('ready');
      setError('');
    } catch (exc) {
      setPhase('error');
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }, [apiBaseUrl, workflowId]);

  useEffect(() => { void refresh(); }, [refresh]);

  const status = run?.status ?? '';
  useEffect(() => {
    if (!status || TERMINAL.has(status) && status !== 'failed') return;
    if (!['running', 'paused', 'reconnecting'].includes(status)) return;
    const timer = setInterval(() => { void refresh(); }, 3000);
    return () => clearInterval(timer);
  }, [refresh, status]);

  const loadTranscript = async (nodeId: string) => {
    if (openTranscript === nodeId) { setOpenTranscript(''); return; }
    setOpenTranscript(nodeId);
    if (transcripts[nodeId]) return;
    setTranscriptBusy(nodeId);
    setError('');
    try {
      const transcript = await api<WorkflowNodeTranscript>(
        apiBaseUrl,
        `/api/workflows/runs/${encodeURIComponent(workflowId)}/transcript?node_id=${encodeURIComponent(nodeId)}`,
      );
      setTranscripts((current) => ({ ...current, [nodeId]: transcript }));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setTranscriptBusy('');
    }
  };

  const amend = async () => {
    setBusy('amend');
    setError('');
    try {
      await api(apiBaseUrl, `/api/workflows/runs/${encodeURIComponent(workflowId)}/amend`, {
        method: 'POST', json: {},
      });
      onToast?.(t('已按原脚本启动新的运行'));
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const mutate = async (action: 'resume' | 'pause' | 'cancel') => {
    setBusy(action);
    setError('');
    try {
      await api(apiBaseUrl, `/api/workflows/runs/${encodeURIComponent(workflowId)}/${action}`, { method: 'POST' });
      onToast?.(action === 'resume' ? t('已恢复工作流') : action === 'pause' ? t('已请求暂停') : t('已请求取消'));
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const spine = useMemo(() => run ? buildRunSpine(run) : [], [run]);
  const events = useMemo(() => {
    const rows = Array.isArray(run?.events) ? run!.events! : [];
    return rows.slice(-80).reverse();
  }, [run]);
  const analysis = run?.analysis;

  if (phase === 'loading') {
    return <section role="status" className="grid gap-2 p-3 text-[12px] text-fg-3"><LoaderCircle size={14} className="animate-spin" />{t('正在加载运行…')}</section>;
  }
  if (phase === 'error' || !run) {
    return <section role="alert" className="grid gap-2 p-3 text-[12px] text-danger"><AlertTriangle size={14} />{error || t('运行加载失败')}</section>;
  }

  return <section aria-label={t('工作流运行')} className="grid gap-3">
    <header className="flex flex-wrap items-center gap-2">
      <div className="min-w-0 flex-1">
        <h3 className="m-0 text-[13px] font-semibold text-fg">{t('运行')} · {run.workflow_id.slice(0, 12)}</h3>
        <p className="m-0 mt-0.5 truncate text-[11px] text-fg-3">{run.graph?.goal || ''}</p>
      </div>
      <span data-testid="workflow-run-status" className="rounded-full bg-sunken px-2 py-0.5 text-[10.5px] text-fg-2">{status}</span>
      {canPause(status) && <button type="button" disabled={busy !== ''} onClick={() => void mutate('pause')} className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[11px] hover:bg-hover disabled:opacity-50"><PauseCircle size={12} />{t('暂停')}</button>}
      {canResume(status) && <button type="button" disabled={busy !== ''} onClick={() => void mutate('resume')} className="inline-flex items-center gap-1 rounded-md bg-brand px-2 py-1 text-[11px] text-on-primary disabled:opacity-50"><PlayCircle size={12} />{t('恢复')}</button>}
      {canCancel(status) && <button type="button" disabled={busy !== ''} onClick={() => void mutate('cancel')} className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[11px] text-danger hover:bg-hover disabled:opacity-50"><Square size={12} />{t('中断')}</button>}
      <button type="button" data-testid="workflow-run-amend" disabled={busy !== ''} onClick={() => void amend()} className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[11px] hover:bg-hover disabled:opacity-50"><RotateCcw size={12} />{t('修改并重跑')}</button>
    </header>
    {error && <p role="alert" className="m-0 rounded-md bg-danger-soft p-2 text-[11.5px] text-danger">{error}</p>}

    <div className="grid min-h-0 gap-3 lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
      <div>
        <h4 className="m-0 mb-1.5 text-[11.5px] font-semibold text-fg-2">{t('节点状态')}</h4>
        <ol data-testid="workflow-run-spine" className="m-0 grid list-none gap-1 p-0">
          {spine.map((node, index) => {
            const sessionId = nodeSessionId(node);
            const transcript = transcripts[node.id];
            const isOpen = openTranscript === node.id;
            return <li key={node.id} className="rounded-lg bg-sunken px-2.5 py-2">
              <div className="flex gap-2">
                <span className="relative flex w-4 shrink-0 justify-center">
                  <NodeIcon visual={node.visual} />
                  {index < spine.length - 1 && <span aria-hidden="true" className="absolute left-1/2 top-4 h-[calc(100%+4px)] w-px -translate-x-1/2 bg-line" />}
                </span>
                <div className="min-w-0 flex-1">
                  <p className="m-0 text-[12px] text-fg">{node.title || node.goal || node.id}</p>
                  <p className="m-0 mt-0.5 text-[10.5px] text-fg-3">
                    {node.visual.label}
                    {typeof node.attempts === 'number' && node.attempts > 0 ? ` · ${t('尝试')} ${node.attempts}` : ''}
                    {node.committed ? ` · ${t('已提交')}` : ''}
                    {node.phase ? ` · ${node.phase}` : ''}
                  </p>
                  {node.error && <p className="m-0 mt-0.5 text-[10.5px] text-danger">{node.error}</p>}
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  <code className="text-[10px] text-fg-3">{node.site_id || node.id}</code>
                  <button type="button" data-testid="workflow-node-transcript-toggle" aria-expanded={isOpen}
                    title={sessionId ? t('查看子代理对话') : t('该节点还没有子代理会话')}
                    onClick={() => void loadTranscript(node.id)}
                    className="inline-flex items-center gap-1 rounded-md border border-line px-1.5 py-0.5 text-[10px] text-fg-2 hover:bg-hover">
                    <MessageSquareText size={10} />{isOpen ? t('收起') : t('对话')}
                  </button>
                </div>
              </div>
              {isOpen && <div data-testid="workflow-node-transcript" className="mt-2 rounded-lg border border-line bg-panel px-2.5 py-2">
                {transcriptBusy === node.id && <p className="m-0 flex items-center gap-1.5 text-[11px] text-fg-3"><LoaderCircle size={11} className="animate-spin" />{t('正在加载子代理对话…')}</p>}
                {transcript && !transcript.available && <p className="m-0 text-[11px] text-fg-3">{transcript.reason || t('该节点还没有子代理会话。')}</p>}
                {transcript?.messages.map((message, messageIndex) => {
                  const parts = splitWorkflowEpilogue(message);
                  return <article key={`${message.message_id ?? messageIndex}`} data-testid="workflow-transcript-message" className="mb-2 last:mb-0">
                    <p className="m-0 text-[10px] font-medium text-fg-3">{message.role === 'assistant' ? t('子代理') : message.role === 'user' ? t('任务指令') : message.role}</p>
                    {parts.body && <pre className="m-0 mt-0.5 whitespace-pre-wrap break-words font-sans text-[11px] leading-5 text-fg-2">{parts.body}</pre>}
                    {parts.epilogue && <details className="mt-1 rounded-md bg-sunken px-2 py-1">
                      <summary className="flex cursor-pointer list-none items-center gap-1 text-[10.5px] text-fg-3"><ChevronDown size={10} />{t('工作流引擎附加说明')}</summary>
                      <pre className="m-0 mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px] leading-4 text-fg-3">{parts.epilogue}</pre>
                    </details>}
                  </article>;
                })}
                {transcript && transcript.available && !transcript.messages.length && <p className="m-0 text-[11px] text-fg-3">{t('这个子代理还没有消息。')}</p>}
                {transcript?.truncated && <p className="m-0 mt-1 text-[10px] text-fg-3">{t('只显示最近的消息。')}</p>}
                {transcript?.output && <div className="mt-1 border-t border-line pt-1"><p className="m-0 text-[10px] font-medium text-fg-3">{t('提交结果')}</p><pre className="m-0 whitespace-pre-wrap break-words text-[10.5px] text-fg-2">{transcript.output.slice(0, 4000)}</pre></div>}
              </div>}
            </li>;
          })}
          {!spine.length && <li className="text-[11px] text-fg-3">{t('该运行没有节点快照。')}</li>}
        </ol>
      </div>

      <div className="grid content-start gap-3">
        <section>
          <h4 className="m-0 mb-1 text-[11.5px] font-semibold text-fg-2">{t('站点与阶段')}</h4>
          <ul className="m-0 grid list-none gap-1 p-0 text-[11px] text-fg-2">
            {(analysis?.sites?.phases || []).map((phaseRow) => <li key={phaseRow.id}>{phaseRow.title} · {phaseRow.sites.length} {t('个站点')}</li>)}
            {!(analysis?.sites?.phases || []).length && <li className="text-fg-3">{t('没有声明阶段；节点按 DAG 顺序执行。')}</li>}
          </ul>
        </section>
        <section>
          <h4 className="m-0 mb-1 text-[11.5px] font-semibold text-fg-2">{t('因果边')}</h4>
          <ul className="m-0 grid list-none gap-1 p-0 font-mono text-[10.5px] text-fg-2">
            {(analysis?.causality?.edges || []).slice(0, 40).map((edge, index) => <li key={`${edge.from}-${edge.to}-${index}`}>{edge.from} → {edge.to}{edge.cross_phase ? ` (${t('跨阶段')})` : ''}</li>)}
            {!(analysis?.causality?.edges || []).length && <li className="font-sans text-fg-3">{t('没有依赖边。')}</li>}
          </ul>
        </section>
        <section>
          <h4 className="m-0 mb-1 text-[11.5px] font-semibold text-fg-2">{t('控制流')}</h4>
          <ul className="m-0 grid list-none gap-1 p-0 text-[11px] text-fg-2">
            {(analysis?.controlFlow?.collections || []).map((collection) => <li key={collection.collection_id}>{collection.collection_id} · {collection.frontier}/{collection.frontier_target}</li>)}
            {analysis?.controlFlow?.terminal_nodes?.length ? <li>{t('终点')} {analysis.controlFlow.terminal_nodes.join(', ')}</li> : null}
            {!(analysis?.controlFlow?.collections || []).length && <li className="text-fg-3">{t('无探索集合；普通 DAG 调度。')}</li>}
          </ul>
        </section>
        <section>
          <h4 className="m-0 mb-1 text-[11.5px] font-semibold text-fg-2">{t('交接边')}</h4>
          <ul className="m-0 grid list-none gap-1 p-0 font-mono text-[10.5px] text-fg-2">
            {(analysis?.handOff?.edges || []).map((edge, index) => <li key={`${edge.from}-${edge.to}-${index}`}>{edge.from} → {edge.to}{edge.subtask_id ? ` [${edge.subtask_id}]` : ''}</li>)}
            {!(analysis?.handOff?.edges || []).length && <li className="font-sans text-fg-3">{t('没有子代理交接。')}</li>}
          </ul>
        </section>
      </div>
    </div>

    <details className="rounded-lg bg-sunken px-2.5 py-1.5">
      <summary className="cursor-pointer text-[11.5px] font-semibold text-fg-2" onClick={() => setEventTail((value) => value + 1)}>
        {t('事件流')} · {run.events?.length ?? 0}
      </summary>
      <ul className="m-0 mt-1 grid max-h-64 list-none gap-0.5 overflow-auto p-0 text-[10.5px] text-fg-2">
        {events.map((event, index) => (
          <li key={`${event.sequence ?? index}-${index}`}>
            <span className="text-fg-3">#{event.sequence ?? '?'}</span> {event.type || ''}{event.node_id ? ` · ${event.node_id}` : ''}{event.message ? ` · ${event.message}` : ''}
          </li>
        ))}
        {eventTail > 0 && !events.length && <li className="text-fg-3">{t('没有事件。')}</li>}
      </ul>
    </details>
  </section>;
}