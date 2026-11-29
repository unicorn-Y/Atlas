import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ChevronDown, ChevronRight, Copy, FolderOpen, RefreshCw, Search, X } from 'lucide-react';
import { api } from '../../services/api';
import styles from '../../App.module.css';
import { cn } from '../../ui/cn';
import { usePanelAlive } from '../settings/panelLifecycle';

/** One content part inside a recorded input message. */
export type TrajectoryPart = {
  type: string;
  text?: string;
  tool_call_id?: string;
  tool_name?: string;
  input?: unknown;
  output?: unknown;
  is_error?: boolean;
  omitted?: boolean;
  media_type?: string | null;
};

export type TrajectoryMessage = {
  role: string;
  content?: string;
  parts?: TrajectoryPart[];
  reasoning?: string;
  name?: string;
  tool_call_id?: string;
  tool_calls?: Array<{ id?: string; name?: string; arguments?: unknown }>;
};

export type TrajectoryRecord = {
  request_id: string;
  run_id?: string;
  session_id?: string;
  attempt?: number;
  started_at?: string;
  completed_at?: string;
  duration_ms?: number | null;
  status?: string;
  query_source?: string;
  model?: { model_id?: string; provider_id?: string; role?: string };
  request?: {
    messages?: TrajectoryMessage[];
    message_count?: number;
    tool_names?: string[];
    omitted_messages?: number;
  };
  response?: {
    finish_reason?: string;
    text?: string;
    reasoning_text?: string;
    refusal?: string;
    response_id?: string;
    model_id?: string;
    tool_calls?: Array<{ id?: string; name?: string; arguments?: unknown }>;
    usage?: Record<string, unknown>;
  } | null;
  error?: { category?: string; detail?: string; status?: number | null } | null;
  snippets?: Array<{ path: string; text: string }>;
  truncated?: boolean;
  preview?: boolean;
};

type TrajectorySettings = {
  enabled: boolean;
  directory: string;
  max_file_bytes: number;
  max_files: number;
  retention_days: number;
  max_record_bytes: number;
  stats?: { files: number; bytes: number };
};

type TrajectoryList = {
  records: TrajectoryRecord[];
  total: number;
  truncated: boolean;
  directory: string;
  enabled: boolean;
};

const SOURCE_LABELS: Record<string, string> = {
  main: '主会话',
  session_title: '标题生成',
  compact: '上下文压缩',
  prompt_enhance: '提示优化',
  target_completion: '目标验证',
  subagent: '子智能体',
  sidecar: '辅助请求',
  unknown: '未知来源',
};

const FINISH_LABELS: Record<string, string> = {
  stop: '正常结束',
  tool_calls: '工具调用',
  length: '达到长度限制',
  max_tokens: '达到长度限制',
  content_filter: '内容过滤',
};

const ROLE_LABELS: Record<string, string> = {
  system: '系统提示词',
  user: '用户消息',
  assistant: '助手消息',
  tool: '工具结果',
};

function sourceLabel(source?: string): string {
  return SOURCE_LABELS[source ?? ''] ?? SOURCE_LABELS.unknown;
}

function finishLabel(reason?: string): string {
  if (!reason) return '';
  return FINISH_LABELS[reason] ?? reason;
}

function formatTime(value?: string): string {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function tokenNumber(usage: Record<string, unknown> | undefined, keys: string[]): number | null {
  if (!usage) return null;
  for (const key of keys) {
    const value = usage[key];
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (typeof value === 'string' && value.trim() && Number.isFinite(Number(value))) return Number(value);
  }
  return null;
}

function usageSummary(record: TrajectoryRecord): string {
  const usage = record.response?.usage;
  const input = tokenNumber(usage, ['input_tokens', 'prompt_tokens']);
  const output = tokenNumber(usage, ['output_tokens', 'completion_tokens']);
  const total = tokenNumber(usage, ['total_tokens']);
  const parts: string[] = [];
  if (input !== null) parts.push(`in ${input}`);
  if (output !== null) parts.push(`out ${output}`);
  if (!parts.length && total !== null) parts.push(`${total} tokens`);
  return parts.join(' · ');
}

function messageText(message: TrajectoryMessage): string {
  if (typeof message.content === 'string' && message.content) return message.content;
  if (Array.isArray(message.parts)) {
    return message.parts
      .map((part) => {
        if (part.type === 'image') return '[图片已省略]';
        if (part.type === 'tool-call') {
          return `[工具调用 ${part.tool_name ?? ''}] ${JSON.stringify(part.input ?? {})}`;
        }
        if (part.type === 'tool-result') {
          return `[工具结果 ${part.tool_name ?? ''}] ${
            typeof part.output === 'string' ? part.output : JSON.stringify(part.output ?? '')
          }`;
        }
        return part.text ?? '';
      })
      .filter(Boolean)
      .join('\n');
  }
  if (message.content) return String(message.content);
  return '';
}

function highlight(text: string, query: string): ReactNode {
  const needle = query.trim();
  if (!needle) return text;
  const lower = text.toLocaleLowerCase();
  const target = needle.toLocaleLowerCase();
  const nodes: ReactNode[] = [];
  let index = 0;
  let key = 0;
  while (index < text.length) {
    const found = lower.indexOf(target, index);
    if (found < 0) {
      nodes.push(text.slice(index));
      break;
    }
    if (found > index) nodes.push(text.slice(index, found));
    nodes.push(
      <mark key={`match-${key++}`} className="rounded bg-warn/25 px-0.5 text-fg">
        {text.slice(found, found + needle.length)}
      </mark>,
    );
    index = found + needle.length;
  }
  return nodes;
}

function CollapsibleText({
  text,
  query,
  limit = 1400,
}: {
  text: string;
  query: string;
  limit?: number;
}) {
  const [open, setOpen] = useState(false);
  if (!text) return <span className="text-fg-3">（空）</span>;
  const clipped = !open && text.length > limit;
  return (
    <div className="grid gap-1">
      <pre className="m-0 max-h-[32rem] overflow-auto whitespace-pre-wrap break-words rounded-md bg-code p-2 font-mono text-[11px] leading-relaxed text-fg">
        {highlight(clipped ? `${text.slice(0, limit)}…` : text, query)}
      </pre>
      {text.length > limit && (
        <button
          type="button"
          className="w-fit text-[11px] text-fg-3 underline decoration-line-strong underline-offset-2"
          onClick={() => setOpen((value) => !value)}
        >
          {open ? t('收起') : t('展开')}
        </button>
      )}
    </div>
  );
}

function JsonBlock({ value, query }: { value: unknown; query: string }) {
  let text = '';
  try {
    text = typeof value === 'string' ? value : JSON.stringify(value ?? {}, null, 2);
  } catch {
    text = String(value);
  }
  return <CollapsibleText text={text} query={query} limit={1000} />;
}

export default function ModelTrajectoryPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [settings, setSettings] = useState<TrajectorySettings | null>(null);
  const [records, setRecords] = useState<TrajectoryRecord[]>([]);
  const [total, setTotal] = useState(0);
  const [truncated, setTruncated] = useState(false);
  const [directory, setDirectory] = useState('');
  const [loading, setLoading] = useState(false);
  const [savingToggle, setSavingToggle] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [draftQuery, setDraftQuery] = useState('');
  const [activeQuery, setActiveQuery] = useState('');
  const [matchIndex, setMatchIndex] = useState(0);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [details, setDetails] = useState<Record<string, TrajectoryRecord>>({});
  const [loadingDetail, setLoadingDetail] = useState<Set<string>>(new Set());
  const recordRefs = useRef<Map<string, HTMLDivElement | null>>(new Map());

  const loadSettings = useCallback(async () => {
    try {
      const next = await api<TrajectorySettings>(apiBaseUrl, '/api/diagnostics/model-trajectory/settings');
      if (alive.current) {
        setSettings(next);
        setDirectory(next.directory);
      }
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, [alive, apiBaseUrl]);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const params = new URLSearchParams({ limit: '200' });
      if (activeQuery.trim()) params.set('q', activeQuery.trim());
      const data = await api<TrajectoryList>(
        apiBaseUrl,
        `/api/diagnostics/model-trajectory?${params.toString()}`,
      );
      if (!alive.current) return;
      setRecords(data.records ?? []);
      setTotal(data.total ?? 0);
      setTruncated(Boolean(data.truncated));
      setDirectory(data.directory || directory);
      setMatchIndex(0);
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [activeQuery, alive, apiBaseUrl, directory]);

  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (matchIndex >= records.length) setMatchIndex(0);
  }, [matchIndex, records.length]);

  const detailFor = (record: TrajectoryRecord): TrajectoryRecord => details[record.request_id] ?? record;

  const loadDetail = async (record: TrajectoryRecord): Promise<void> => {
    if (details[record.request_id] || loadingDetail.has(record.request_id)) return;
    setLoadingDetail((previous) => new Set(previous).add(record.request_id));
    try {
      const data = await api<{ record: TrajectoryRecord }>(
        apiBaseUrl,
        `/api/diagnostics/model-trajectory/${encodeURIComponent(record.request_id)}`,
      );
      if (alive.current) setDetails((previous) => ({ ...previous, [record.request_id]: data.record }));
    } catch (reason) {
      if (alive.current) setMessage(t(`读取完整记录失败：${reason instanceof Error ? reason.message : String(reason)}`));
    } finally {
      if (alive.current) {
        setLoadingDetail((previous) => {
          const next = new Set(previous);
          next.delete(record.request_id);
          return next;
        });
      }
    }
  };

  const toggleRecord = (record: TrajectoryRecord) => {
    const open = expanded.has(record.request_id);
    setExpanded((previous) => {
      const next = new Set(previous);
      if (open) next.delete(record.request_id);
      else next.add(record.request_id);
      return next;
    });
    if (!open) void loadDetail(record);
  };

  const setAllExpanded = (open: boolean) => {
    if (!open) {
      setExpanded(new Set());
      return;
    }
    setExpanded(new Set(records.map((record) => record.request_id)));
    for (const record of records) void loadDetail(record);
  };

  const toggleEnabled = async (enabled: boolean) => {
    setSavingToggle(true);
    setError('');
    try {
      const next = await api<TrajectorySettings>(
        apiBaseUrl,
        '/api/diagnostics/model-trajectory/settings',
        { method: 'PUT', json: { enabled } },
      );
      if (alive.current) {
        setSettings(next);
        setDirectory(next.directory);
        setMessage(enabled ? t('已开启模型调用轨迹记录；仅保存在本机并自动脱敏。') : t('已关闭模型调用轨迹记录；已有记录不会被删除。'));
      }
      await load();
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (alive.current) setSavingToggle(false);
    }
  };

  const openFolder = async () => {
    try {
      const result = await api<{ opened: boolean; path: string }>(
        apiBaseUrl,
        '/api/diagnostics/model-trajectory/open-folder',
        { method: 'POST' },
      );
      if (alive.current) {
        setDirectory(result.path);
        setMessage(result.opened ? t(`已打开模型轨迹目录：${result.path}`) : t(`模型轨迹目录：${result.path}`));
      }
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    }
  };

  const copyRecord = async (record: TrajectoryRecord) => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(detailFor(record), null, 2));
      if (alive.current) setMessage(t('已复制该次模型调用记录。'));
    } catch {
      if (alive.current) setMessage(t('无法访问剪贴板；请展开后手动选择复制。'));
    }
  };

  const goMatch = (delta: number) => {
    if (!records.length) return;
    const next = (matchIndex + delta + records.length) % records.length;
    setMatchIndex(next);
    recordRefs.current.get(records[next].request_id)?.scrollIntoView({ block: 'nearest' });
  };

  const summary = useMemo(() => {
    let input = 0;
    let output = 0;
    let counted = false;
    for (const record of records) {
      const usage = record.response?.usage;
      const inputValue = tokenNumber(usage, ['input_tokens', 'prompt_tokens']);
      const outputValue = tokenNumber(usage, ['output_tokens', 'completion_tokens']);
      if (inputValue !== null) { input += inputValue; counted = true; }
      if (outputValue !== null) { output += outputValue; counted = true; }
    }
    return counted ? `输入 ${input} · 输出 ${output}` : '';
  }, [records]);

  const enabled = settings?.enabled === true;

  return (
    <section className={styles.settingsCard} aria-label={t('模型调用轨迹')}>
      <div className={styles.settingsCardHeading}>
        <h2 className="m-0">{t('模型调用轨迹')}</h2>
        <div className="flex flex-wrap gap-2">
          <button className={styles.settingsActionSecondary} type="button" onClick={() => void openFolder()}>
            <FolderOpen className="mr-1 inline size-3.5" aria-hidden />
            {t('打开所在目录')}
          </button>
          <button className={styles.settingsActionSecondary} type="button" disabled={loading} onClick={() => void load()}>
            <RefreshCw className={cn('mr-1 inline size-3.5', loading && 'animate-spin')} aria-hidden />
            {loading ? t('正在加载…') : t('刷新')}
          </button>
        </div>
      </div>
      <p>
        {t('可选记录每次模型请求的输入消息、输出、思考过程、工具调用、用量、尝试次数、结束原因和调用来源。默认关闭；开启后仅写入本机 data/model-io 目录，写入前会脱敏并按大小自动轮换。')}
      </p>
      <div className="set-list my-3">
        <div className="set-row">
          <div className="min-w-0">
            <div className="text-fg">{t('记录模型请求与响应原文')}</div>
            <small>
              {t(`上限：单文件 ${Math.round((settings?.max_file_bytes ?? 0) / (1024 * 1024))} MB · ${settings?.max_files ?? 3} 个文件 · 保留 ${settings?.retention_days ?? 7} 天。`)}
            </small>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label={t('记录模型请求与响应原文')}
            className="switch"
            disabled={savingToggle || settings === null}
            onClick={() => void toggleEnabled(!enabled)}
          />
        </div>
        {settings?.stats && (
          <div className="set-row">
            <small className="text-fg-3 [overflow-wrap:anywhere]">
              {t(`当前 ${settings.stats.files} 个文件，共 ${(settings.stats.bytes / 1024).toFixed(1)} KB；目录：${settings.directory}`)}
            </small>
          </div>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <label className="relative min-w-[16rem] flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-fg-3" aria-hidden />
          <input
            aria-label={t('搜索模型调用轨迹')}
            value={draftQuery}
            onChange={(event) => setDraftQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                setActiveQuery(draftQuery.trim());
                setMatchIndex(0);
              }
            }}
            placeholder={t('搜索输入、思考、输出、工具参数…')}
            className="w-full rounded border border-line bg-surface py-1.5 pl-7 pr-2 text-[12px] text-fg"
          />
        </label>
        <button className={styles.settingsActionSecondary} type="button" onClick={() => { setActiveQuery(draftQuery.trim()); setMatchIndex(0); }}>
          {t('搜索')}
        </button>
        {activeQuery && (
          <>
            <span className="text-[11px] text-fg-3">
              {records.length ? `${matchIndex + 1}/${records.length}` : t('无匹配')}
            </span>
            <button className={styles.settingsActionSecondary} type="button" disabled={!records.length} onClick={() => goMatch(-1)} aria-label={t('上一个匹配项')}>
              ↑
            </button>
            <button className={styles.settingsActionSecondary} type="button" disabled={!records.length} onClick={() => goMatch(1)} aria-label={t('下一个匹配项')}>
              ↓
            </button>
            <button className={styles.settingsActionSecondary} type="button" onClick={() => { setDraftQuery(''); setActiveQuery(''); }} aria-label={t('关闭搜索')}>
              <X className="size-3.5" aria-hidden />
            </button>
          </>
        )}
        <button className={styles.settingsActionSecondary} type="button" onClick={() => setAllExpanded(true)}>{t('全部展开')}</button>
        <button className={styles.settingsActionSecondary} type="button" onClick={() => setAllExpanded(false)}>{t('全部收起')}</button>
      </div>

      {error && <p className={styles.settingsError} role="alert">{error}</p>}
      {message && <p role="status" className="text-[12px] text-fg-2 [overflow-wrap:anywhere]">{message}</p>}

      <p className="m-0 mt-3 text-[11.5px] text-fg-3">
        {t(`${total} 次调用`)}
        {summary ? ` · ${summary}` : ''}
        {truncated ? ` · ${t('记录过多，仅展示最近的调用')}` : ''}
      </p>

      {!enabled && !records.length && !loading && (
        <p className="m-0 mt-2 text-[12px] text-fg-3">
          {t('模型调用轨迹默认关闭。开启后，下一次模型请求开始记录。')}
        </p>
      )}
      {enabled && !records.length && !loading && !error && (
        <p className="m-0 mt-2 text-[12px] text-fg-3">
          {t('还没有模型调用记录。发起一次对话后这里会出现轨迹。')}
        </p>
      )}

      {records.length > 0 && (
        <div className="mt-3 grid max-h-[44rem] gap-2 overflow-auto pr-1">
          {records.map((record, index) => {
            const open = expanded.has(record.request_id);
            const shown = detailFor(record);
            const usage = usageSummary(record);
            const isMatch = index === matchIndex && Boolean(activeQuery);
            return (
              <div
                key={record.request_id}
                ref={(element) => { recordRefs.current.set(record.request_id, element); }}
                className={cn(
                  'rounded-xl border border-line bg-surface',
                  isMatch && 'ring-2 ring-warn/60',
                )}
              >
                <button
                  type="button"
                  aria-expanded={open}
                  onClick={() => toggleRecord(record)}
                  className="flex w-full items-start gap-2 p-2.5 text-left"
                >
                  {open ? <ChevronDown className="mt-0.5 size-3.5 shrink-0 text-fg-3" aria-hidden /> : <ChevronRight className="mt-0.5 size-3.5 shrink-0 text-fg-3" aria-hidden />}
                  <span className="grid min-w-0 flex-1 gap-0.5">
                    <span className="flex flex-wrap items-center gap-1.5">
                      <strong className="text-[12px] font-medium text-fg">{record.model?.model_id || t('未知模型')}</strong>
                      <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10px] text-fg-2">{t(sourceLabel(record.query_source))}</span>
                      {record.attempt !== undefined && record.attempt > 1 && (
                        <span className="text-[10px] text-fg-3">{t(`第 ${record.attempt} 次尝试`)}</span>
                      )}
                      {record.status && record.status !== 'ok' && <span className="text-[10px] text-danger">{record.status}</span>}
                    </span>
                    <span className="truncate text-[10.5px] text-fg-3">
                      {formatTime(record.started_at)}
                      {record.duration_ms != null ? ` · ${record.duration_ms} ms` : ''}
                      {record.response?.finish_reason ? ` · ${t(finishLabel(record.response.finish_reason))}` : ''}
                      {usage ? ` · ${usage}` : ''}
                      {` · ${record.request_id.slice(0, 12)}`}
                    </span>
                    {activeQuery && record.snippets?.length ? (
                      <span className="mt-0.5 line-clamp-2 text-[10.5px] text-fg-2">
                        {highlight(record.snippets[0].text, activeQuery)}
                      </span>
                    ) : null}
                  </span>
                  <span
                    role="button"
                    tabIndex={0}
                    aria-label={t('复制内容')}
                    className="rounded p-1 text-fg-3 hover:bg-hover"
                    onClick={(event) => { event.stopPropagation(); void copyRecord(record); }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        event.stopPropagation();
                        void copyRecord(record);
                      }
                    }}
                  >
                    <Copy className="size-3.5" aria-hidden />
                  </span>
                </button>

                {open && (
                  <div className="grid gap-3 border-t border-line p-3">
                    <section className="grid gap-1.5" aria-label={t('输入')}>
                      <div className="flex items-center justify-between gap-2">
                        <h3 className="m-0 text-[11.5px] font-semibold text-fg-2">
                          {t('输入')} · {shown.request?.message_count ?? shown.request?.messages?.length ?? 0} {t('条消息')}
                        </h3>
                        <button type="button" className="text-[10.5px] text-fg-3 underline decoration-line-strong underline-offset-2" onClick={() => void copyRecord(record)}>
                          {t('复制内容')}
                        </button>
                      </div>
                      {shown.request?.omitted_messages ? (
                        <p className="m-0 text-[10.5px] text-fg-3">{t(`已省略 ${shown.request.omitted_messages} 条较早消息（存储有上限）`)}</p>
                      ) : null}
                      <div className="grid gap-2">
                        {(shown.request?.messages ?? []).map((entry, messageIndex) => (
                          <div key={`${record.request_id}-message-${messageIndex}`} className="rounded-lg border border-line/70 bg-sunken/40 p-2">
                            <div className="mb-1 text-[10.5px] font-medium text-fg-2">
                              {t(ROLE_LABELS[entry.role] ?? entry.role)}
                              {entry.name ? ` · ${entry.name}` : ''}
                            </div>
                            <CollapsibleText text={messageText(entry)} query={activeQuery} />
                            {entry.reasoning ? (
                              <div className="mt-1">
                                <div className="text-[10px] text-fg-3">{t('思考过程')}</div>
                                <CollapsibleText text={entry.reasoning} query={activeQuery} limit={800} />
                              </div>
                            ) : null}
                            {entry.tool_calls?.length ? (
                              <div className="mt-1 grid gap-1">
                                {entry.tool_calls.map((call, callIndex) => (
                                  <div key={`${record.request_id}-message-${messageIndex}-call-${callIndex}`} className="text-[10.5px] text-fg-2">
                                    <span className="font-mono">{call.name ?? 'tool'}</span>
                                    <JsonBlock value={call.arguments} query={activeQuery} />
                                  </div>
                                ))}
                              </div>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    </section>

                    <section className="grid gap-1.5" aria-label={t('输出')}>
                      <h3 className="m-0 text-[11.5px] font-semibold text-fg-2">{t('输出')}</h3>
                      {shown.response?.text ? <CollapsibleText text={shown.response.text} query={activeQuery} /> : <span className="text-[11px] text-fg-3">{t('无文本输出（可能只有工具调用）')}</span>}
                      {shown.response?.reasoning_text ? (
                        <div>
                          <div className="text-[10px] text-fg-3">{t('思考过程')}</div>
                          <CollapsibleText text={shown.response.reasoning_text} query={activeQuery} />
                        </div>
                      ) : null}
                      {shown.response?.refusal ? (
                        <div>
                          <div className="text-[10px] text-fg-3">{t('拒答')}</div>
                          <CollapsibleText text={shown.response.refusal} query={activeQuery} />
                        </div>
                      ) : null}
                      {shown.response?.tool_calls?.length ? (
                        <div className="grid gap-1">
                          <div className="text-[10px] text-fg-3">{t('工具调用')}</div>
                          {shown.response.tool_calls.map((call, callIndex) => (
                            <div key={`${record.request_id}-response-call-${callIndex}`} className="text-[10.5px] text-fg-2">
                              <span className="font-mono">{call.name ?? 'tool'}</span>
                              <JsonBlock value={call.arguments} query={activeQuery} />
                            </div>
                          ))}
                        </div>
                      ) : null}
                      {shown.response?.usage && Object.keys(shown.response.usage).length > 0 ? (
                        <div className="flex flex-wrap gap-x-3 gap-y-1 text-[10.5px] text-fg-3">
                          {Object.entries(shown.response.usage).map(([key, value]) => (
                            <span key={`${record.request_id}-usage-${key}`}>
                              {key}: <span className="tabular-nums text-fg-2">{typeof value === 'object' ? JSON.stringify(value) : String(value)}</span>
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </section>

                    {shown.error && (
                      <section className="grid gap-1" aria-label={t('错误')}>
                        <h3 className="m-0 text-[11.5px] font-semibold text-danger">{t('错误')} {shown.error.category ?? ''}</h3>
                        <CollapsibleText text={shown.error.detail ?? ''} query={activeQuery} />
                      </section>
                    )}
                    {shown.truncated && <p className="m-0 text-[10.5px] text-fg-3">{t('该记录超过存储上限，部分内容已截断。')}</p>}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
      {loadingDetail.size > 0 && <p className="m-0 text-[10.5px] text-fg-3">{t('正在读取完整记录…')}</p>}
      {directory && <p className="m-0 mt-2 text-[10.5px] text-fg-3 [overflow-wrap:anywhere]">{directory}</p>}
    </section>
  );
}
