import { localizeTable, t } from '../../services/i18n';
/**
 * MCP server settings, adapted to Atlas's existing MCP API.
 * Form/list interaction patterns ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f:
 * packages/ui/src/settings/McpSettingsSection.tsx, McpServerForm.tsx, and McpServerList.tsx (Apache-2.0).
 * Local/remote server configuration patterns also referenced anomalyco/opencode@7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937:
 * packages/app/src/settings/servers/ (MIT).
 */
import { Fragment, useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Cable, Check, Copy, KeyRound, LoaderCircle, Plus, RefreshCw, RotateCw, ShieldCheck, Trash2, X } from 'lucide-react';
import styles from '../../App.module.css';
import { Button } from '../../ui/Button';
import { EditorDialog } from '../../ui/EditorDialog';
import { cn } from '../../ui/cn';
import { usePanelAlive } from './panelLifecycle';
import { useAtlasStore } from '../../store/useAtlasStore';
import {
  addMcpServer,
  cancelMcpOAuth,
  loadMcpManagerOverview,
  loadMcpOAuthStatus,
  loadMcpServers,
  loadMcpStartupProgress,
  loadMcpWorkspaceTrust,
  removeMcpServer,
  restartMcpServer,
  reconnectFailedMcpServers,
  revokeMcpOAuthToken,
  setMcpWorkspaceTrust,
  startMcpOAuth,
  type McpOAuthStatus,
  type McpPluginServerRow,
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
  if (!server.enabled) return t("已停用");
  if (server.connected || server.state === 'connected') return t("已连接");
  if (server.state === 'starting' || server.state === 'connecting') return t("连接中");
  if (server.state === 'failed' || server.state === 'error') return t("连接失败");
  if (server.state === 'stopped') return t("已停止");
  return t("未连接");
}

function statusTone(server: McpServerRow): { dot: string; text: string } {
  if (!server.enabled || server.state === 'stopped') return { dot: 'bg-fg-3', text: 'text-fg-3' };
  if (server.connected || server.state === 'connected') return { dot: 'bg-ok', text: 'text-ok' };
  if (server.state === 'failed' || server.state === 'error') return { dot: 'bg-danger', text: 'text-danger' };
  return { dot: 'bg-warn', text: 'text-warn' };
}

export type McpFailureKind = 'transport' | 'auth' | 'protocol' | 'tool_list' | 'timeout' | 'permission' | 'unknown'
  | 'config_invalid' | 'runtime_unavailable' | 'process_start_failed' | 'connection_timeout'
  | 'protocol_negotiation_failed' | 'unexpected_disconnect' | 'official_origin_untrusted'
  | 'not_authenticated' | 'coding_plan_required' | 'server_not_found' | 'server_unavailable'
  | 'rate_limited' | 'server_internal_error' | 'protocol_error' | 'status_unavailable';

export interface McpFailureDiagnostics {
  failure_kind?: string | null;
  request_id?: string | null;
  server_request_id?: string | null;
  plugin_id?: string | null;
  detail?: string | null;
}

export interface McpFailureSummary {
  kind: McpFailureKind;
  label: string;
  hint: string;
  requestId: string;
  serverRequestId: string;
  pluginId: string;
  detail: string;
}

const FAILURE_LABELS: Record<McpFailureKind, string> = localizeTable({
  transport: '传输失败',
  auth: '认证失败',
  protocol: '协议错误',
  tool_list: '工具列表失败',
  timeout: '连接超时',
  permission: '权限不足',
  unknown: '未知错误',
  config_invalid: '配置无效',
  runtime_unavailable: '运行时不可用',
  process_start_failed: '进程启动失败',
  connection_timeout: '连接超时',
  protocol_negotiation_failed: '协议协商失败',
  unexpected_disconnect: '连接意外断开',
  official_origin_untrusted: '官方来源不受信任',
  not_authenticated: '未认证',
  coding_plan_required: '需要编码套餐',
  server_not_found: '服务不存在',
  server_unavailable: '服务不可用',
  rate_limited: '请求过于频繁',
  server_internal_error: '服务内部错误',
  protocol_error: '协议错误',
  status_unavailable: '状态不可用',
});

const FAILURE_HINTS: Record<McpFailureKind, string> = localizeTable({
  transport: '无法建立或维持与 MCP 服务的连接，请检查地址、网络或启动命令。',
  auth: '服务拒绝了凭据，请检查令牌或完成 OAuth 授权后重试。',
  protocol: '服务返回了无法解析的 MCP/JSON-RPC 响应，请确认服务端协议版本。',
  tool_list: '已连接，但读取工具列表失败，请检查服务端 tools/list 实现或工具数量限制。',
  timeout: '等待服务响应超时，请检查服务是否卡住或网络较慢。',
  permission: '启动命令或文件缺少执行权限，请检查权限设置。',
  unknown: '连接失败，未能识别具体原因，可查看下方详情。',
  config_invalid: '服务配置无效或缺少必填项，请修正后重试。',
  runtime_unavailable: 'MCP 运行时尚未就绪，请稍后重试或检查服务状态。',
  process_start_failed: '本地进程未能启动，请检查命令、参数与依赖是否可执行。',
  connection_timeout: '连接阶段超时，请检查服务地址、防火墙或启动耗时。',
  protocol_negotiation_failed: '与服务端的 MCP 协议版本协商失败，请检查服务端支持版本。',
  unexpected_disconnect: '连接过程中被服务端或网络意外断开，请重试。',
  official_origin_untrusted: '官方服务的来源不在可信列表中，已拒绝携带凭据连接。',
  not_authenticated: '尚未完成官方服务认证，请配置凭据或重新授权。',
  coding_plan_required: '该官方服务需要有效的编码套餐 entitlement，请升级或检查账号。',
  server_not_found: '请求的服务不存在，请检查服务名称或地址。',
  server_unavailable: '服务暂时不可用，请稍后重试。',
  rate_limited: '请求触发了服务端限流，请稍后重试。',
  server_internal_error: '服务端返回内部错误，请查看详情或联系服务提供方。',
  protocol_error: '协议层错误，请检查服务端实现与版本。',
  status_unavailable: '无法读取服务状态，请稍后重试。',
});

const FAILURE_STATES = new Set([
  'failed', 'error', 'unreachable', 'auth-needed', 'auth_needed', 'authorization_required', 'needs_authorization',
]);

function isFailureState(state: string): boolean {
  return FAILURE_STATES.has(state);
}

/** Localize one backend `failure_kind`; unknown values fail closed to 未知错误. */
export function mcpFailureSummary(failure?: McpFailureDiagnostics | null): McpFailureSummary | null {
  const raw = typeof failure?.failure_kind === 'string' ? failure.failure_kind.trim() : '';
  if (!raw) return null;
  const kind: McpFailureKind = raw in FAILURE_LABELS ? raw as McpFailureKind : 'unknown';
  return {
    kind,
    label: FAILURE_LABELS[kind],
    hint: FAILURE_HINTS[kind],
    requestId: typeof failure?.request_id === 'string' ? failure.request_id.trim() : '',
    serverRequestId: typeof failure?.server_request_id === 'string' ? failure.server_request_id.trim() : '',
    pluginId: typeof failure?.plugin_id === 'string' ? failure.plugin_id.trim() : '',
    detail: typeof failure?.detail === 'string' ? failure.detail.trim() : '',
  };
}

function failureTone(kind: McpFailureKind): string {
  if (kind === 'auth' || kind === 'permission' || kind === 'transport'
    || kind === 'not_authenticated' || kind === 'official_origin_untrusted' || kind === 'server_unavailable'
    || kind === 'server_internal_error') return 'bg-danger-soft text-danger';
  if (kind === 'timeout' || kind === 'tool_list' || kind === 'protocol' || kind === 'protocol_error'
    || kind === 'connection_timeout' || kind === 'protocol_negotiation_failed' || kind === 'rate_limited'
    || kind === 'coding_plan_required' || kind === 'process_start_failed' || kind === 'config_invalid') {
    return 'bg-warn-soft text-warn';
  }
  return 'bg-sunken text-fg-2';
}

interface McpManagerOverview {
  diagnostics: Record<string, McpFailureDiagnostics>;
  pluginServers: McpPluginServerRow[];
  pluginIds: Record<string, string>;
}

/** Read manager diagnostics plus plugin-declared server rows. */
async function loadMcpManagerOverviewRow(baseUrl: string): Promise<McpManagerOverview> {
  try {
    const overview = await loadMcpManagerOverview(baseUrl);
    return {
      diagnostics: Object.fromEntries(overview.servers
        .filter((row) => typeof row.name === 'string')
        .map((row) => [row.name as string, {
          failure_kind: row.failure_kind,
          request_id: row.request_id,
          server_request_id: row.server_request_id,
          plugin_id: row.plugin_id,
          detail: row.detail,
        }])),
      pluginServers: overview.pluginServers,
      pluginIds: {
        ...Object.fromEntries(overview.pluginServers
          .filter((row) => row.name && row.plugin_id)
          .map((row) => [row.name, row.plugin_id])),
        ...Object.fromEntries(overview.servers
          .filter((row): row is typeof row & { name: string; plugin_id: string } => typeof row.name === 'string' && typeof row.plugin_id === 'string')
          .map((row) => [row.name, row.plugin_id])),
      },
    };
  } catch {
    // Diagnostics are additive: an older backend without the route must not
    // break the server list itself.
    return { diagnostics: {}, pluginServers: [], pluginIds: {} };
  }
}

export interface McpOAuthSummary {
  label: string;
  tone: 'ok' | 'warn' | 'muted';
  detail: string;
  canAuthorize: boolean;
  canRevoke: boolean;
  pending: boolean;
}

/** One status line for the OAuth row: pending / authorized / reauth / signed out. */
export function mcpOAuthSummary(status?: McpOAuthStatus | null): McpOAuthSummary {
  if (!status) return { label: t("授权状态未知"), tone: 'muted', detail: '', canAuthorize: true, canRevoke: false, pending: false };
  if (status.pending) return {
    label: t("等待浏览器授权回调"), tone: 'warn', detail: t("在浏览器完成授权后，这里会自动更新。"),
    canAuthorize: false, canRevoke: false, pending: true,
  };
  if (status.authorized && !status.needs_reauth) {
    const seconds = status.expires_in_seconds;
    const expiry = seconds == null ? '' : seconds <= 0 ? '已过期' : seconds < 3600 ? `剩余 ${Math.max(1, Math.round(seconds / 60))} 分钟` : `剩余 ${Math.round(seconds / 3600)} 小时`;
    return {
      label: t("OAuth 已授权"), tone: 'ok',
      detail: [expiry, status.has_refresh_token ? t("可自动续期") : t("无刷新令牌")].filter(Boolean).join(' · '),
      canAuthorize: false, canRevoke: true, pending: false,
    };
  }
  if (status.needs_reauth) return {
    label: t("需要重新授权"), tone: 'warn',
    detail: status.invalid_reason || t("令牌已过期且没有可用的刷新令牌。"),
    canAuthorize: true, canRevoke: true, pending: false,
  };
  if (status.flow_status === 'failed' || status.flow_status === 'cancelled') return {
    label: status.flow_status === 'failed' ? t("授权失败") : t("授权已取消"),
    tone: status.flow_status === 'failed' ? 'warn' : 'muted',
    detail: status.flow_status === 'failed' ? t("请检查服务配置后重试。") : '',
    canAuthorize: true, canRevoke: false, pending: false,
  };
  return {
    label: t("尚未授权"), tone: 'muted',
    detail: status.invalid_reason || t("远程服务要求 OAuth 时，在这里发起授权。"),
    canAuthorize: true, canRevoke: Boolean(status.has_access_token), pending: false,
  };
}

function parseEnv(raw: string): Record<string, string> {
  if (!raw.trim()) return {};
  let value: unknown;
  try { value = JSON.parse(raw) as unknown; }
  catch { throw new Error(t("环境变量必须是有效的 JSON 对象。")); }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(t("环境变量必须是键值对象，例如 {\"API_KEY\":\"…\"}。"));
  }
  const entries = Object.entries(value as Record<string, unknown>);
  if (entries.some(([key, item]) => !key.trim() || typeof item !== 'string')) {
    throw new Error(t("环境变量的键和值都必须是非空字符串。"));
  }
  return Object.fromEntries(entries) as Record<string, string>;
}

function makeRequest(draft: Draft): McpServerRequest {
  const name = draft.name.trim();
  if (!name) throw new Error(t("请填写服务名称。"));
  if (draft.transport === 'stdio') {
    if (!draft.command.trim()) throw new Error(t("stdio 服务需要启动命令。"));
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
  catch { throw new Error(t("请填写有效的远程服务 URL。")); }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(t("远程服务 URL 必须使用 HTTP 或 HTTPS。"));
  }
  return { name, transport: 'sse', url };
}

export default function McpServersPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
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
  const [oauth, setOauth] = useState<Record<string, McpOAuthStatus | null>>({});
  const [oauthBusy, setOauthBusy] = useState('');
  const [oauthNotice, setOauthNotice] = useState('');
  const [oauthError, setOauthError] = useState('');
  const [revokeConfirm, setRevokeConfirm] = useState('');
  const [failureDiagnostics, setFailureDiagnostics] = useState<Record<string, McpFailureDiagnostics>>({});
  const [pluginServers, setPluginServers] = useState<McpPluginServerRow[]>([]);
  const [pluginIds, setPluginIds] = useState<Record<string, string>>({});
  const [workspaceTrust, setWorkspaceTrust] = useState<Record<string, boolean>>({});
  const [trustBusy, setTrustBusy] = useState('');
  const [copiedRequestId, setCopiedRequestId] = useState('');
  const oauthRequest = useRef(0);
  const workspace = useAtlasStore((state) => state.conversations.find((item) => item.id === state.activeConversationId)?.workspace) || '';

  const loadTrust = useCallback(async (names: string[]) => {
    if (!workspace || !names.length) { setWorkspaceTrust({}); return; }
    const entries = await Promise.all(names.map(async (name) => {
      try { return [name, (await loadMcpWorkspaceTrust(apiBaseUrl, name, workspace)).trusted] as const; }
      catch { return [name, false] as const; }
    }));
    if (alive.current) setWorkspaceTrust(Object.fromEntries(entries));
  }, [alive, apiBaseUrl, workspace]);

  const loadOauth = useCallback(async (names: string[]) => {
    const request = ++oauthRequest.current;
    const entries = await Promise.all(names.map(async (name) => {
      try { return [name, await loadMcpOAuthStatus(apiBaseUrl, name)] as const; }
      catch { return [name, null] as const; }
    }));
    if (request !== oauthRequest.current) return;
    setOauth((current) => Object.fromEntries(entries.map(([name, status]) => [name, status ?? current[name] ?? null])));
  }, [apiBaseUrl]);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [loaded, progress, overview] = await Promise.all([
        loadMcpServers(apiBaseUrl), loadMcpStartupProgress(apiBaseUrl), loadMcpManagerOverviewRow(apiBaseUrl),
      ]);
      if (!alive.current) return;
      setServers(loaded);
      setStartupProgress(progress.slice(-24).reverse());
      setFailureDiagnostics(overview.diagnostics);
      setPluginServers(overview.pluginServers);
      setPluginIds(overview.pluginIds);
      await Promise.all([
        loadOauth(loaded.map(({ name }) => name)),
        loadTrust(loaded.map(({ name }) => name)),
      ]);
    }
    catch (cause) { if (alive.current) setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { if (alive.current) setLoading(false); }
  }, [alive, apiBaseUrl, loadOauth, loadTrust]);

  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => {
    const timer = window.setInterval(() => {
      void Promise.all([loadMcpServers(apiBaseUrl), loadMcpStartupProgress(apiBaseUrl), loadMcpManagerOverviewRow(apiBaseUrl)]).then(([loaded, progress, overview]) => {
        setServers(loaded); setStartupProgress(progress.slice(-24).reverse());
        setFailureDiagnostics(overview.diagnostics); setPluginServers(overview.pluginServers); setPluginIds(overview.pluginIds);
      }).catch(() => undefined);
    }, busy.startsWith('restart:') || busy.startsWith('reconnect') || busy === 'add' ? 450 : 1200);
    return () => window.clearInterval(timer);
  }, [apiBaseUrl, busy, loadTrust]);
  // While a PKCE flow is waiting for its browser callback, poll the
  // secret-free status route until it settles; the panel then shows the
  // authorized record and revoke action in place.
  const oauthPolling = Object.values(oauth).some((status) => Boolean(status?.pending));
  const serverNames = JSON.stringify(servers.map(({ name }) => name).sort());
  useEffect(() => {
    if (!oauthPolling) return;
    const names = JSON.parse(serverNames) as string[];
    let active = true;
    let timer: number;
    const schedule = () => {
      timer = window.setTimeout(async () => {
        await loadOauth(names);
        if (active) schedule();
      }, 1800);
    };
    schedule();
    return () => { active = false; window.clearTimeout(timer); };
  }, [oauthPolling, serverNames, loadOauth]);

  const authorize = async (server: McpServerRow) => {
    if (oauthBusy) return;
    setOauthBusy(`authorize:${server.name}`);
    setOauthError(''); setOauthNotice(''); setRevokeConfirm('');
    try {
      const result = await startMcpOAuth(apiBaseUrl, server.name);
      if (result.status === 'failed') {
        setOauthError(result.error || '无法完成授权，请检查服务配置后重试。');
        await loadOauth(servers.map(({ name }) => name));
        return;
      }
      const url = result.authorization_url || '';
      if (url && result.status === 'pending') {
        let opened = false;
        if (window.atlasDesktop?.openExternal) {
          try { opened = await window.atlasDesktop.openExternal(url); } catch { opened = false; }
        }
        if (!opened) {
          try { window.open(url, '_blank', 'noopener'); } catch { /* popup blocked; the link stays below */ }
        }
      }
      setOauthNotice(result.status === 'authorized'
        ? `${server.name} 已完成授权。`
        : result.message || '授权流程已启动。请在浏览器完成授权。');
      await loadOauth(servers.map(({ name }) => name));
    } catch (cause) { setOauthError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setOauthBusy(''); }
  };

  const revoke = async (name: string) => {
    if (oauthBusy) return;
    if (revokeConfirm !== name) { setRevokeConfirm(name); return; }
    setRevokeConfirm('');
    setOauthBusy(`revoke:${name}`);
    setOauthError(''); setOauthNotice('');
    try {
      const result = await revokeMcpOAuthToken(apiBaseUrl, name);
      setOauthNotice(result.revoked ? `已撤销 ${name} 的本地授权记录；下次连接需要重新授权。` : `${name} 没有可撤销的授权记录。`);
      await loadOauth(servers.map(({ name }) => name));
    } catch (cause) { setOauthError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setOauthBusy(''); }
  };

  const cancelAuthorization = async (name: string) => {
    if (oauthBusy) return;
    setOauthBusy(`cancel:${name}`);
    setOauthError(''); setOauthNotice('');
    try {
      const result = await cancelMcpOAuth(apiBaseUrl, name);
      if (result.cancelled) setOauthNotice(`已取消 ${name} 的授权。`);
      await loadOauth(servers.map(({ name }) => name));
    } catch (cause) { setOauthError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setOauthBusy(''); }
  };

  const copyRequestId = async (value: string) => {
    try {
      const clipboard = typeof navigator === 'undefined' ? undefined : navigator.clipboard;
      if (!clipboard?.writeText) return;
      await clipboard.writeText(value);
      setCopiedRequestId(value);
    } catch {
      // Clipboard permission can be denied; the id remains selectable text.
    }
  };

  const toggleWorkspaceTrust = async (name: string) => {
    if (!workspace) return;
    setTrustBusy(`trust:${name}`);
    setError(''); setNotice('');
    try {
      const trusted = !workspaceTrust[name];
      const result = await setMcpWorkspaceTrust(apiBaseUrl, name, workspace, trusted);
      setWorkspaceTrust((current) => ({ ...current, [name]: result.trusted }));
      setNotice(trusted ? t(`已信任 ${name} 在当前工作区运行。`) : t(`已撤销 ${name} 在当前工作区的信任。`));
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setTrustBusy(''); }
  };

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
      setNotice(t(`已添加 ${created.name}，发现 ${created.tool_count} 个工具。`));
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
      setNotice(t(`已重启 ${name}，当前有 ${result.tool_count} 个工具。`));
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
        ? t(`批量重连完成：成功 ${result.succeeded} 个，失败 ${result.failed} 个（并发上限 ${result.concurrency_limit}）。`)
        : t("没有失败、重连中或待授权的已启用 MCP 服务。"));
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
      setNotice(t(`已移除 ${name}。`));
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
  return <div className={styles.settingsPage} aria-label={t("MCP 服务管理")}>
    <section className={styles.settingsCard}>
      <div className={styles.settingsCardHeading}>
        <h2>{t(`已配置服务`)}</h2>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={loading || Boolean(busy)} onClick={() => void refresh()}>
            {loading ? <LoaderCircle className="spin" aria-hidden /> : <RefreshCw aria-hidden />}{t("刷新")}
          </Button>
          <Button variant="secondary" disabled={Boolean(busy) || !reconnectable} onClick={() => void reconnectFailed()}>
            {busy === 'reconnect-all' ? <LoaderCircle className="spin" aria-hidden /> : <RotateCw aria-hidden />}{t("重连失败服务")}
          </Button>
          <Button variant="primary" disabled={Boolean(busy)} onClick={() => { setFormOpen(true); setFormError(''); setNotice(''); }}>
            <Plus aria-hidden />{t("添加 MCP 服务")}
          </Button>
        </div>
      </div>
      <p className="m-0 text-[11px] text-fg-3">{t(`声明 ui:// HTML 资源的服务可在“MCP 资源”面板中以隔离 App 页面打开；页面能力需逐项授权。`)}</p>

      {error && <p className={styles.settingsError} role="alert">{error}</p>}
      {notice && <p className={styles.settingsStatus} role="status">{notice}</p>}
      {oauthError && <p className={styles.settingsError} role="alert">{t(`MCP 授权未完成：${oauthError}`)}</p>}
      {oauthNotice && <p className={styles.settingsStatus} role="status" data-mcp-oauth-notice>{oauthNotice}</p>}
      {busy === 'reconnect-all' && <p role="status" aria-live="polite" className={styles.settingsStatus}>{t(`正在按最多 3 个并发连接重试问题服务；启动进度会在下方更新。`)}</p>}
      {reconnectReport && <section aria-label={t("批量重连结果")} className="grid gap-1 rounded-xl bg-sunken p-3 text-[12px]">
        <strong className="tabular-nums">{t(`逐服务器结果：成功 ${reconnectReport.succeeded} · 失败 ${reconnectReport.failed} · 共 ${reconnectReport.selected}`)}</strong>
        {reconnectReport.results.map((result) => <div key={result.name} role={result.ok ? 'status' : 'alert'} className="[overflow-wrap:anywhere]">{t(`${result.ok ? '已连接' : '失败'} · ${result.name} · ${result.state} · ${result.tool_count} 个工具${result.reason ? ` · ${result.reason}` : ''}`)}</div>)}
      </section>}

      {startupProgress.length > 0 && <details className="rounded-xl bg-sunken px-3 py-2.5 text-[12px] text-fg-2" open={startupProgress.some((event) => ['connecting', 'initializing', 'discovering_tools'].includes(event.state))}>
        <summary className="cursor-pointer select-none">{t(`启动进度（${startupProgress.length} 条）`)}</summary>
        <ol className="m-0 mt-2 grid gap-1.5 pl-5">
          {startupProgress.map((event, index) => <li key={`${event.server}:${event.timestamp}:${index}`} className="min-w-0 [overflow-wrap:anywhere]">
            <span className={event.state === 'failed' ? 'text-danger' : event.state === 'ready' ? 'text-ok' : 'text-fg-2'}>{event.server} · {event.message}</span>
            <time className="ml-2 tabular-nums text-[11px] text-fg-3">{new Date(event.timestamp).toLocaleTimeString()}</time>
          </li>)}
        </ol>
      </details>}

      <div className="set-list" aria-label={t("MCP 服务列表")} aria-busy={loading}>
        {[...servers]
          .sort((a, b) => (pluginIds[a.name] || '').localeCompare(pluginIds[b.name] || '') || a.name.localeCompare(b.name))
          .map((server, index, ordered) => {
          const tone = statusTone(server);
          const status = oauth[server.name];
          const summary = mcpOAuthSummary(status);
          const showOauth = server.transport === 'sse' || Boolean(status?.authorized || status?.pending || status?.needs_reauth);
          const authUrl = status?.authorization_url || '';
          const diagnostic = failureDiagnostics[server.name] ?? (server as McpServerRow & McpFailureDiagnostics);
          const failure = isFailureState(server.state) ? mcpFailureSummary(diagnostic) : null;
          const pluginId = pluginIds[server.name] || '';
          const previousPlugin = index === 0 ? '' : (pluginIds[ordered[index - 1].name] || '');
          return <Fragment key={server.name}>
            {pluginId !== previousPlugin && <p data-mcp-plugin-group={pluginId || 'manual'} className="m-0 px-1 pt-2 text-[11px] font-medium uppercase tracking-wide text-fg-3">
              {pluginId ? t(`插件 · ${pluginId}`) : t("手动配置")}
            </p>}
            <article className="set-row settings-adaptive-row" data-mcp-server={server.name} data-mcp-plugin={pluginId || undefined}>
            <div className="grid min-w-0 gap-1.5">
              <div className="flex min-w-0 items-center gap-2">
                <Cable size={16} className="shrink-0 text-fg-3" aria-hidden />
                <strong className="min-w-0 truncate font-mono text-[13px] font-medium text-fg">{server.name}</strong>
                {pluginId && <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t(`插件 ${pluginId}`)}</span>}
                {server.always_load && <span data-mcp-always-load={server.name} className="rounded-md bg-brand-soft px-1.5 py-0.5 text-[10px] text-brand">{t("常驻工具")}</span>}
                {server.negotiated_protocol_version && <span data-mcp-protocol={server.negotiated_protocol_version} className="rounded-md bg-sunken px-1.5 py-0.5 font-mono text-[10px] text-fg-3">{server.negotiated_protocol_version}</span>}
              </div>
              <span className="text-[11.5px] tabular-nums text-fg-3">{t(`${server.transport === 'stdio' ? '本地 stdio' : server.transport === 'sse' ? '远程 SSE' : '传输方式未知'} · ${server.tool_count} 个工具`)}{server.cached_tools?.length ? t(` · 缓存目录 ${server.cached_tools.length} 个`) : ''}</span>
              {server.blocking_reason && <p className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] leading-[1.5] text-danger [overflow-wrap:anywhere]">{server.blocking_reason}</p>}
              {failure && <div data-mcp-failure={server.name} className="grid gap-1.5 rounded-lg bg-sunken px-2.5 py-2 text-[12px] leading-[1.5]">
                <span className="flex flex-wrap items-center gap-2">
                  <span data-mcp-failure-badge={failure.kind} className={cn('inline-flex items-center rounded-md px-1.5 py-0.5 text-[11px] font-medium', failureTone(failure.kind))}>{failure.label}</span>
                  {failure.pluginId && <span data-mcp-failure-plugin={failure.pluginId} className="rounded-md bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t(`插件 ${failure.pluginId}`)}</span>}
                  {failure.requestId && <>
                    <span className="text-fg-3">request ID</span>
                    <code data-mcp-request-id={failure.requestId} className="select-all font-mono text-[11px] text-fg-2 [overflow-wrap:anywhere]">{failure.requestId}</code>
                    <Button variant="ghost" size="sm" aria-label={t(`复制 request ID ${failure.requestId}`)} onClick={() => void copyRequestId(failure.requestId)}>
                      {copiedRequestId === failure.requestId ? <Check aria-hidden /> : <Copy aria-hidden />}
                      {copiedRequestId === failure.requestId ? t("已复制") : t("复制")}
                    </Button>
                  </>}
                  {failure.serverRequestId && <>
                    <span className="text-fg-3">server request ID</span>
                    <code data-mcp-server-request-id={failure.serverRequestId} className="select-all font-mono text-[11px] text-fg-2 [overflow-wrap:anywhere]">{failure.serverRequestId}</code>
                  </>}
                </span>
                <p className="m-0 text-fg-2">{failure.hint}</p>
                {failure.detail && <p data-mcp-failure-detail={server.name} className="m-0 border-t border-line pt-1.5 font-mono text-[11px] text-fg-3 [overflow-wrap:anywhere]">{failure.detail}</p>}
              </div>}
              {server.tools.length > 0 && <details className="min-w-0 text-[12px] text-fg-3">
                <summary className="cursor-pointer select-none">{t(`查看工具（${server.tools.length}）`)}</summary>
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
              {workspace && <div data-mcp-workspace-trust={server.name} className="flex flex-wrap items-center justify-end gap-1.5 text-[11px]">
                <span className={workspaceTrust[server.name] ? 'text-ok' : 'text-fg-3'}>
                  {workspaceTrust[server.name] ? t("工作区已信任") : t("工作区未信任")}
                </span>
                <Button variant="ghost" size="sm" disabled={Boolean(trustBusy)} aria-label={t(`信任工作区 ${server.name}`)} onClick={() => void toggleWorkspaceTrust(server.name)}>
                  {trustBusy === `trust:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : <ShieldCheck aria-hidden />}
                  {workspaceTrust[server.name] ? t("撤销信任") : t("信任此工作区")}
                </Button>
              </div>}
              {showOauth && <div data-mcp-oauth={server.name} className="mt-1 grid w-full gap-1.5 rounded-lg bg-sunken/70 px-2.5 py-2 text-left">
                <span className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
                  <KeyRound size={12} aria-hidden className="shrink-0 text-fg-3" />
                  <span className={cn('inline-flex items-center gap-1', summary.tone === 'ok' ? 'text-ok' : summary.tone === 'warn' ? 'text-warn' : 'text-fg-2')}>
                    {summary.pending ? <LoaderCircle size={11} className="spin" aria-hidden /> : summary.tone === 'ok' ? <ShieldCheck size={11} aria-hidden /> : <KeyRound size={11} aria-hidden />}
                    {summary.label}
                  </span>
                  {summary.detail && <span className="text-fg-3">{summary.detail}</span>}
                </span>
                <span className="flex flex-wrap items-center gap-1.5">
                  {summary.canAuthorize && <Button variant="secondary" size="sm" disabled={Boolean(oauthBusy)} onClick={() => void authorize(server)}>
                    {oauthBusy === `authorize:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : <ShieldCheck aria-hidden />}{t("开始授权")}
                  </Button>}
                  {summary.canRevoke && <Button variant={revokeConfirm === server.name ? 'danger' : 'ghost'} size="sm" disabled={Boolean(oauthBusy)}
                    onClick={() => void revoke(server.name)} onBlur={() => setRevokeConfirm((current) => current === server.name ? '' : current)}>
                    {oauthBusy === `revoke:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : revokeConfirm === server.name ? <X aria-hidden /> : <KeyRound aria-hidden />}
                    {revokeConfirm === server.name ? t("再点一次撤销授权") : t("撤销授权")}
                  </Button>}
                  {summary.pending && authUrl && <a href={authUrl} target="_blank" rel="noreferrer" className="text-[11.5px] text-brand underline underline-offset-2">{t(`重新打开授权页面`)}</a>}
                  {summary.pending && <Button variant="ghost" size="sm" disabled={Boolean(oauthBusy)} onClick={() => void cancelAuthorization(server.name)}>
                    <X aria-hidden />{t("取消授权")}
                  </Button>}
                </span>
              </div>}
              <div className="flex flex-wrap justify-end gap-1.5">
                <Button variant="ghost" disabled={!server.connected || Boolean(busy)} onClick={() => void restart(server.name)}>
                  {busy === `restart:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : <RotateCw aria-hidden />}{t("重启")}
                </Button>
                <Button variant={confirmRemove === server.name ? 'danger' : 'ghost'} disabled={!server.connected || Boolean(busy)}
                  onClick={() => void remove(server.name)} onBlur={() => setConfirmRemove((current) => current === server.name ? '' : current)}>
                  {busy === `remove:${server.name}` ? <LoaderCircle className="spin" aria-hidden /> : confirmRemove === server.name ? <X aria-hidden /> : <Trash2 aria-hidden />}
                  {confirmRemove === server.name ? t("再点一次确认移除") : t("移除")}
                </Button>
              </div>
            </div>
            </article>
          </Fragment>;
        })}
        {pluginServers.length > 0 && <p data-mcp-plugin-declared className="m-0 px-1 pt-3 text-[11px] font-medium uppercase tracking-wide text-fg-3">{t(`插件声明但未加载的服务（${pluginServers.length}）`)}</p>}
        {pluginServers.map((server) => <article key={`plugin:${server.plugin_id}:${server.name}`} data-mcp-plugin-server={server.name} data-mcp-plugin={server.plugin_id} className="set-row settings-adaptive-row opacity-80">
          <div className="grid min-w-0 gap-1.5">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <Cable size={16} className="shrink-0 text-fg-3" aria-hidden />
              <strong className="min-w-0 truncate font-mono text-[13px] font-medium text-fg">{server.name}</strong>
              <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t(`插件 ${server.plugin_id}`)}</span>
              <span className="rounded-md bg-warn-soft px-1.5 py-0.5 text-[10px] text-warn">{t("未加载")}</span>
            </div>
            <span className="text-[11.5px] text-fg-3">
              {server.plugin_enabled ? t("插件已启用，但该服务尚未连接") : t("插件已停用")} · {server.plugin_state}
            </span>
          </div>
          <span className="self-center text-[11px] text-fg-3">{t("仅声明")}</span>
        </article>)}
      </div>
      {!loading && !servers.length && !error && <p className="m-0 rounded-xl bg-sunken px-3.5 py-4 text-[12.5px] text-fg-3">{t(`还没有可显示的 MCP 服务。可以添加一个本地或远程服务。`)}</p>}
    </section>

    {formOpen && <EditorDialog title={t("添加 MCP 服务")} description={t("选择本地进程或远程地址，配置好后即可连接。")}
      onSubmit={(event) => void submit(event)} onClose={closeEditor} submitLabel={t("添加并连接")}
      busy={busy === 'add'} error={formError}>
      <div className={styles.settingsForm}>
        <label>{t("服务名称")}
          <input className={fieldClass} required value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} placeholder={t("例如 filesystem")} disabled={Boolean(busy)} />
        </label>
        <label>{t("连接方式")}
          <select className={fieldClass} value={draft.transport} onChange={(event) => setDraft({ ...draft, transport: event.target.value as McpTransport })} disabled={Boolean(busy)}>
            <option value="stdio">{t(`本地进程（stdio）`)}</option>
            <option value="sse">{t(`远程服务（SSE）`)}</option>
          </select>
        </label>
        {draft.transport === 'stdio' ? <>
          <label>{t("启动命令")}
            <input className={fieldClass} required value={draft.command} onChange={(event) => setDraft({ ...draft, command: event.target.value })} placeholder="npx" disabled={Boolean(busy)} />
          </label>
          <label>{t("参数（每行一个）")}
            <textarea className={cn(fieldClass, 'min-h-20 resize-y font-mono')} value={draft.args} onChange={(event) => setDraft({ ...draft, args: event.target.value })} placeholder={'-y\n@modelcontextprotocol/server-filesystem\nD:/workspace'} disabled={Boolean(busy)} />
          </label>
          <label>{t("工作目录（可选）")}
            <input className={fieldClass} value={draft.cwd} onChange={(event) => setDraft({ ...draft, cwd: event.target.value })} placeholder={t("留空使用默认目录")} disabled={Boolean(busy)} />
          </label>
          <label>{t("环境变量 JSON（可选）")}
            <textarea className={cn(fieldClass, 'min-h-20 resize-y font-mono')} value={draft.env} onChange={(event) => setDraft({ ...draft, env: event.target.value })} placeholder={'{\n  "API_KEY": "…"\n}'} disabled={Boolean(busy)} />
          </label>
          <span className="text-[11.5px] text-fg-3">{t(`环境变量会写入 Atlas MCP 配置文件。请只填入需要传给该本地进程的值。`)}</span>
        </> : <label>{t("远程 SSE URL")}
          <input className={fieldClass} required type="url" value={draft.url} onChange={(event) => setDraft({ ...draft, url: event.target.value })} placeholder="https://example.com/sse" disabled={Boolean(busy)} />
        </label>}
      </div>
    </EditorDialog>}
  </div>;
}
