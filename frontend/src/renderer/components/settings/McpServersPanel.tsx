/**
 * MCP server settings, adapted to Atlas's existing MCP API.
 * Form/list interaction patterns ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f:
 * packages/ui/src/settings/McpSettingsSection.tsx, McpServerForm.tsx, and McpServerList.tsx (Apache-2.0).
 * Local/remote server configuration patterns also referenced anomalyco/opencode@7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937:
 * packages/app/src/settings/servers/ (MIT).
 */
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { Cable, LoaderCircle, Plus, RefreshCw, RotateCw, Trash2, X } from 'lucide-react';
import styles from '../../App.module.css';
import { Button } from '../../ui/Button';
import { EditorDialog } from '../../ui/EditorDialog';
import { cn } from '../../ui/cn';
import {
  addMcpServer,
  loadMcpServers,
  loadMcpStartupProgress,
  removeMcpServer,
  restartMcpServer,
  reconnectFailedMcpServers,
  type McpReconnectReport,
  type McpServerRequest,
  type McpServerRow,
  type McpTransport,
  type McpStartupProgress,
} from '../../services/mcpSettingsApi';

type Draft = {
  name: string;
  transport: McpTransport;
  command: string;
  args: string;
  env: string;
  cwd: string;
  url: string;
};

const EMPTY_DRAFT: Draft = {
  name: '', transport: 'stdio', command: '', args: '', env: '', cwd: '', url: '',
};

const fieldClass = 'h-9 w-full rounded-lg border border-line bg-sunken px-3 text-[13px] text-fg placeholder:text-fg-3 outline-none focus:border-brand disabled:opacity-60';

function statusLabel(server: McpServerRow): string {
  if (!server.enabled) return '已停用';
  if (server.connected || server.state === 'connected') return '已连接';
  if (server.state === 'starting' || server.state === 'connecting') return '连接中';
  if (server.state === 'failed' || server.state === 'error') return '连接失败';
  if (server.state === 'stopped') return '已停止';
  return '未连接';
}

function statusTone(server: McpServerRow): { dot: string; text: string } {
  if (!server.enabled || server.state === 'stopped') return { dot: 'bg-fg-3', text: 'text-fg-3' };
  if (server.connected || server.state === 'connected') return { dot: 'bg-ok', text: 'text-ok' };
  if (server.state === 'failed' || server.state === 'error') return { dot: 'bg-danger', text: 'text-danger' };
  return { dot: 'bg-warn', text: 'text-warn' };
}

function parseEnv(raw: string): Record<string, string> {
  if (!raw.trim()) return {};
  let value: unknown;
  try { value = JSON.parse(raw) as unknown; }
  catch { throw new Error('环境变量必须是有效的 JSON 对象。'); }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('环境变量必须是键值对象，例如 {"API_KEY":"…"}。');
  }
  const entries = Object.entries(value as Record<string, unknown>);
  if (entries.some(([key, item]) => !key.trim() || typeof item !== 'string')) {
    throw new Error('环境变量的键和值都必须是非空字符串。');
  }
  return Object.fromEntries(entries) as Record<string, string>;
}

function makeRequest(draft: Draft): McpServerRequest {
  const name = draft.name.trim();
  if (!name) throw new Error('请填写服务名称。');
  if (draft.transport === 'stdio') {
    if (!draft.command.trim()) throw new Error('stdio 服务需要启动命令。');
    return {
      name,
      transport: 'stdio',
      command: draft.command.trim(),
      args: draft.args.split(/\r?\n/).map((part) => part.trim()).filter(Boolean),
      env: parseEnv(draft.env),
      ...(draft.cwd.trim() ? { cwd: draft.cwd.trim() } : {}),
    };
  }
  const url = draft.url.trim();
  let parsed: URL;
  try { parsed = new URL(url); }
  catch { throw new Error('请填写有效的远程服务 URL。'); }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('远程服务 URL 必须使用 HTTP 或 HTTPS。');
  }
  return { name, transport: 'sse', url };
}

export default function McpServersPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [servers, setServers] = useState<McpServerRow[]>([]);
  const [startupProgress, setStartupProgress] = useState<McpStartupProgress[]>([]);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [formOpen, setFormOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [formError, setFormError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmRemove, setConfirmRemove] = useState('');
  const [reconnectReport, setReconnectReport] = useState<McpReconnectReport | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [loaded, progress] = await Promise.all([loadMcpServers(apiBaseUrl), loadMcpStartupProgress(apiBaseUrl)]);
      setServers(loaded);
      setStartupProgress(progress.slice(-24).reverse());
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setLoading(false); }
  }, [apiBaseUrl]);

  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => {
    const timer = window.setInterval(() => {
      void Promise.all([loadMcpServers(apiBaseUrl), loadMcpStartupProgress(apiBaseUrl)]).then(([loaded, progress]) => {
        setServers(loaded); setStartupProgress(progress.slice(-24).reverse());
      }).catch(() => undefined);
    }, busy.startsWith('restart:') || busy.startsWith('reconnect') || busy === 'add' ? 450 : 1200);
    return () => window.clearInterval(timer);
  }, [apiBaseUrl, busy]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setFormError('');
    setNotice('');
    let request: McpServerRequest;
    try { request = makeRequest(draft); }
    catch (cause) { setFormError(cause instanceof Error ? cause.message : String(cause)); return; }
    setBusy('add');
    try {
      const created = await addMcpServer(apiBaseUrl, request);
      setNotice(`已添加 ${created.name}，发现 ${created.tool_count} 个工具。`);
      setDraft(EMPTY_DRAFT);
      setFormOpen(false);
      await refresh();
    } catch (cause) {
      setFormError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(''); }
  };

  const restart = async (name: string) => {
    setBusy(`restart:${name}`);
    setError(''); setNotice('');
    try {
      const result = await restartMcpServer(apiBaseUrl, name);
      setNotice(`已重启 ${name}，当前有 ${result.tool_count} 个工具。`);
      await refresh();
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(''); }
  };

  const reconnectFailed = async () => {
    setBusy('reconnect-all'); setError(''); setNotice(''); setReconnectReport(null);
    try {
      const result = await reconnectFailedMcpServers(apiBaseUrl);
      setReconnectReport(result);
      setNotice(result.selected
        ? `批量重连完成：成功 ${result.succeeded} 个，失败 ${result.failed} 个（并发上限 ${result.concurrency_limit}）。`
        : '没有失败、重连中或待授权的已启用 MCP 服务。');
      await refresh();
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(''); }
  };

  const remove = async (name: string) => {
    if (confirmRemove !== name) { setConfirmRemove(name); return; }
    setBusy(`remove:${name}`);
    setError(''); setNotice(''); setConfirmRemove('');
    try {
      await removeMcpServer(apiBaseUrl, name);
      setNotice(`已移除 ${name}。`);
      await refresh();
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(''); }
  };

  const closeEditor = () => {
    if (busy) return;
    setFormOpen(false);
    setDraft(EMPTY_DRAFT);
    setFormError('');
  };
  const reconnectable = servers.some((server) => server.enabled && ['failed', 'error', 'reconnecting', 'auth-needed', 'auth_needed', 'authorization_required', 'needs_authorization'].includes(server.state));
  return <div className={styles.settingsPage} aria-label="MCP 服务管理">
    <section className={styles.settingsCard}>
      <div className={styles.settingsCardHeading}>
        <h2>已配置服务</h2>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={loading || Boolean(busy)} onClick={() => void refresh()}>
            {loading ? <LoaderCircle className="spin" aria-hidden /> : <RefreshCw aria-hidden />}刷新
          </Button>
          <Button variant="secondary" disabled={Boolean(busy) || !reconnectable} onClick={() => void reconnectFailed()}>
            {busy === 'reconnect-all' ? <LoaderCircle className="spin" aria-hidden /> : <RotateCw aria-hidden />}重连失败服务
          </Button>
          <Button variant="primary" disabled={Boolean(busy)} onClick={() => { setFormOpen(true); setFormError(''); setNotice(''); }}>
            <Plus aria-hidden />添加 MCP 服务
          </Button>
        </div>
      </div>

      {error && <p className={styles.settingsError} role="alert">{error}</p>}
      {notice && <p className={styles.settingsStatus} role="status">{notice}</p>}
      {busy === 'reconnect-all' && <p role="status" aria-live="polite" className={styles.settingsStatus}>正在按最多 3 个并发连接重试问题服务；启动进度会在下方更新。</p>}
      {reconnectReport && <section aria-label="批量重连结果" className="grid gap-1 rounded-xl bg-sunken p-3 text-[12px]">
        <strong className="tabular-nums">逐服务器结果：成功 {reconnectReport.succeeded} · 失败 {reconnectReport.failed} · 共 {reconnectReport.selected}</strong>
        {reconnectReport.results.map((result) => <div key={result.name} role={result.ok ? 'status' : 'alert'} className="[overflow-wrap:anywhere]">{result.ok ? '已连接' : '失败'} · {result.name} · {result.state} · {result.tool_count} 个工具{result.reason ? ` · ${result.reason}` : ''}</div>)}
      </section>}

      {startupProgress.length > 0 && <details className="rounded-xl bg-sunken px-3 py-2.5 text-[12px] text-fg-2" open={startupProgress.some((event) => ['connecting', 'initializing', 'discovering_tools'].includes(event.state))}>
        <summary className="cursor-pointer select-none">启动进度（{startupProgress.length} 条）</summary>
        <ol className="m-0 mt-2 grid gap-1.5 pl-5">
          {startupProgress.map((event, index) => <li key={`${event.server}:${event.timestamp}:${index}`} className="min-w-0 [overflow-wrap:anywhere]">
            <span className={event.state === 'failed' ? 'text-danger' : event.state === 'ready' ? 'text-ok' : 'text-fg-2'}>{event.server} · {event.message}</span>
            <time className="ml-2 tabular-nums text-[11px] text-fg-3">{new Date(event.timestamp).toLocaleTimeString()}</time>
          </li>)}
        </ol>
      </details>}

      <div className="set-list" aria-label="MCP 服务列表" aria-busy={loading}>
        {servers.map((server) => {
          const tone = statusTone(server);
          return <article key={server.name} className="set-row settings-adaptive-row">
            <div className="grid min-w-0 gap-1.5">
              <div className="flex min-w-0 items-center gap-2">
                <Cable size={16} className="shrink-0 text-fg-3" aria-hidden />
                <strong className="min-w-0 truncate font-mono text-[13px] font-medium text-fg">{server.name}</strong>
              </div>
              <span className="text-[11.5px] tabular-nums text-fg-3">{server.transport === 'stdio' ? '本地 stdio' : server.transport === 'sse' ? '远程 SSE' : '传输方式未知'} · {server.tool_count} 个工具</span>
              {server.blocking_reason && <p className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] leading-[1.5] text-danger [overflow-wrap:anywhere]">{server.blocking_reason}</p>}
              {server.tools.length > 0 && <details className="min-w-0 text-[12px] text-fg-3">
                <summary className="cursor-pointer select-none">查看工具（{server.tools.length}）</summary>
                <ul className="m-0 mt-1.5 grid gap-1 pl-5">
                  {server.tools.map((tool) => <li key={tool} className="[overflow-wrap:anywhere]">{tool}</li>)}
                </ul>
              </details>}
            </div>
            <div className="grid justify-items-end gap-2">
              <span className={cn('inline-flex items-center gap-1.5 text-[12px]', tone.text)}>
                <i className={cn('size-1.5 rounded-full', tone.dot)} aria-hidden />
                {statusLabel(server)}
              </span>
              <div className="flex flex-wrap justify-end gap-1.5">
                <Button variant="ghost" disabled={!server.connected || Boolean(busy)} onClick={() => void restart(server.name)}>
                  {busy === `restart:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : <RotateCw aria-hidden />}重启
                </Button>
                <Button variant={confirmRemove === server.name ? 'danger' : 'ghost'} disabled={!server.connected || Boolean(busy)}
                  onClick={() => void remove(server.name)} onBlur={() => setConfirmRemove((current) => current === server.name ? '' : current)}>
                  {busy === `remove:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : confirmRemove === server.name ? <X aria-hidden /> : <Trash2 aria-hidden />}
                  {confirmRemove === server.name ? '再点一次确认移除' : '移除'}
                </Button>
              </div>
            </div>
          </article>;
        })}
      </div>
      {!loading && !servers.length && !error && <p className="m-0 rounded-xl bg-sunken px-3.5 py-4 text-[12.5px] text-fg-3">还没有可显示的 MCP 服务。可以添加一个本地或远程服务。</p>}
    </section>

    {formOpen && <EditorDialog title="添加 MCP 服务" description="选择本地进程或远程地址，配置好后即可连接。"
      onSubmit={(event) => void submit(event)} onClose={closeEditor} submitLabel="添加并连接"
      busy={busy === 'add'} error={formError}>
      <div className={styles.settingsForm}>
        <label>服务名称
          <input className={fieldClass} required value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} placeholder="例如 filesystem" disabled={Boolean(busy)} />
        </label>
        <label>连接方式
          <select className={fieldClass} value={draft.transport} onChange={(event) => setDraft({ ...draft, transport: event.target.value as McpTransport })} disabled={Boolean(busy)}>
            <option value="stdio">本地进程（stdio）</option>
            <option value="sse">远程服务（SSE）</option>
          </select>
        </label>
        {draft.transport === 'stdio' ? <>
          <label>启动命令
            <input className={fieldClass} required value={draft.command} onChange={(event) => setDraft({ ...draft, command: event.target.value })} placeholder="npx" disabled={Boolean(busy)} />
          </label>
          <label>参数（每行一个）
            <textarea className={cn(fieldClass, 'min-h-20 resize-y font-mono')} value={draft.args} onChange={(event) => setDraft({ ...draft, args: event.target.value })} placeholder={'-y\n@modelcontextprotocol/server-filesystem\nD:/workspace'} disabled={Boolean(busy)} />
          </label>
          <label>工作目录（可选）
            <input className={fieldClass} value={draft.cwd} onChange={(event) => setDraft({ ...draft, cwd: event.target.value })} placeholder="留空使用默认目录" disabled={Boolean(busy)} />
          </label>
          <label>环境变量 JSON（可选）
            <textarea className={cn(fieldClass, 'min-h-20 resize-y font-mono')} value={draft.env} onChange={(event) => setDraft({ ...draft, env: event.target.value })} placeholder={'{\n  "API_KEY": "…"\n}'} disabled={Boolean(busy)} />
          </label>
          <span className="text-[11.5px] text-fg-3">环境变量会写入 Atlas MCP 配置文件。请只填入需要传给该本地进程的值。</span>
        </> : <label>远程 SSE URL
          <input className={fieldClass} required type="url" value={draft.url} onChange={(event) => setDraft({ ...draft, url: event.target.value })} placeholder="https://example.com/sse" disabled={Boolean(busy)} />
        </label>}
      </div>
    </EditorDialog>}
  </div>;
}
