import { t } from './i18n';
/**
 * Atlas MCP settings API adapter. UI interaction patterns are informed by
 * zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f (Apache-2.0) and
 * anomalyco/opencode@7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937 (MIT).
 */
export type McpTransport = 'stdio' | 'sse';

export interface McpServerToolListItem {
  name: string;
  tool_count: number;
  tools: string[];
}

export interface McpRuntimeServer {
  name: string;
  enabled: boolean;
  transport: McpTransport | 'unknown';
  connected: boolean;
  state: string;
  tool_count: number;
  blocking_reason?: string | null;
  plugin_id?: string | null;
  always_load?: boolean;
  cached_tools?: string[];
  protocol_version?: string | null;
  negotiated_protocol_version?: string | null;
}

export interface McpServerRow extends McpRuntimeServer {
  tools: string[];
  server_request_id?: string | null;
}

/** A server declared by a plugin manifest but absent from the manager list. */
export interface McpPluginServerRow {
  name: string;
  plugin_id: string;
  plugin_enabled: boolean;
  plugin_loaded: boolean;
  plugin_state: string;
  declared: boolean;
  state: string;
  enabled: boolean;
  transport: string;
  tool_count: number;
  tools: string[];
}

export interface McpServerRequest {
  name: string;
  transport: McpTransport;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  url?: string;
}

interface DependencyCheckResponse {
  mcp_servers?: McpRuntimeServer[];
  mcp_runtime?: { startup_progress?: McpStartupProgress[] };
}

export interface McpStartupProgress {
  server: string;
  state: string;
  message: string;
  transport: string;
  timestamp: string;
}
export interface McpReconnectReport {
  selected: number; succeeded: number; failed: number; concurrency_limit: number;
  results: Array<{ name: string; ok: boolean; state: string; tool_count: number; reason: string | null }>;
}

interface McpServerListResponse {
  servers?: McpServerToolListItem[];
}

async function request<T>(baseUrl: string, path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${baseUrl}${path}`, {
    ...init,
    headers: { ...(init?.body ? { 'Content-Type': 'application/json' } : {}), ...init?.headers },
  });
  const text = await response.text();
  let body: unknown;
  try { body = text ? JSON.parse(text) as unknown : null; } catch { body = text; }
  if (!response.ok) {
    const detail = body && typeof body === 'object' && 'detail' in body ? String(body.detail) : '';
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return body as T;
}

export async function loadMcpServers(baseUrl: string): Promise<McpServerRow[]> {
  const [liveResult, runtimeResult] = await Promise.allSettled([
    request<McpServerListResponse>(baseUrl, '/api/mcp/servers'),
    request<DependencyCheckResponse>(baseUrl, '/api/runtime/dependency-check'),
  ]);
  if (liveResult.status === 'rejected' && runtimeResult.status === 'rejected') {
    throw liveResult.reason instanceof Error ? liveResult.reason : new Error(t("无法读取 MCP 服务"));
  }

  const toolsByName = new Map<string, string[]>();
  if (liveResult.status === 'fulfilled') {
    for (const server of liveResult.value.servers ?? []) toolsByName.set(server.name, server.tools ?? []);
  }
  const runtimeServers = runtimeResult.status === 'fulfilled' ? runtimeResult.value.mcp_servers ?? [] : [];
  const rows: McpServerRow[] = runtimeServers.map((server) => ({
    ...server,
    tools: toolsByName.get(server.name) ?? [],
  }));

  if (!runtimeServers.length && liveResult.status === 'fulfilled') {
    for (const server of liveResult.value.servers ?? []) {
      rows.push({
        name: server.name,
        enabled: true,
        transport: 'unknown',
        connected: true,
        state: 'connected',
        tool_count: server.tool_count,
        tools: server.tools ?? [],
      });
    }
  }
  return rows;
}

export async function loadMcpStartupProgress(baseUrl: string): Promise<McpStartupProgress[]> {
  const result = await request<DependencyCheckResponse>(baseUrl, '/api/runtime/dependency-check');
  return result.mcp_runtime?.startup_progress ?? [];
}

export interface McpManagerOverviewRow extends McpRuntimeServer {
  failure_kind?: string | null;
  request_id?: string | null;
  server_request_id?: string | null;
  detail?: string | null;
}

export interface McpManagerOverview {
  servers: McpManagerOverviewRow[];
  pluginServers: McpPluginServerRow[];
}

/** Manager status plus plugin-declared servers, including not-yet-loaded rows. */
export async function loadMcpManagerOverview(baseUrl: string): Promise<McpManagerOverview> {
  const body = await request<{ servers?: McpManagerOverviewRow[]; plugin_servers?: McpPluginServerRow[] }>(
    baseUrl, '/api/mcp/manager/servers',
  );
  return { servers: body.servers ?? [], pluginServers: body.plugin_servers ?? [] };
}

export interface McpWorkspaceTrust {
  workspace: string;
  server_key: string;
  trusted: boolean;
}

export function loadMcpWorkspaceTrust(baseUrl: string, name: string, workspace: string): Promise<McpWorkspaceTrust> {
  const suffix = new URLSearchParams({ workspace }).toString();
  return request(baseUrl, `/api/mcp/manager/servers/${encodeURIComponent(name)}/workspace-trust?${suffix}`);
}

export function setMcpWorkspaceTrust(
  baseUrl: string, name: string, workspace: string, trusted: boolean,
): Promise<McpWorkspaceTrust> {
  return request(baseUrl, `/api/mcp/manager/servers/${encodeURIComponent(name)}/workspace-trust`, {
    method: 'PUT', body: JSON.stringify({ workspace, trusted }),
  });
}

export function addMcpServer(baseUrl: string, config: McpServerRequest): Promise<McpServerToolListItem> {
  return request(baseUrl, '/api/mcp/servers', { method: 'POST', body: JSON.stringify(config) });
}

export function restartMcpServer(baseUrl: string, name: string): Promise<McpServerToolListItem> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}/restart`, { method: 'POST' });
}

export function reconnectFailedMcpServers(baseUrl: string): Promise<McpReconnectReport> {
  return request(baseUrl, '/api/mcp/servers/reconnect-failed', { method: 'POST', body: '{}' });
}

/** Secret-free authorization state for one server (never returns token material). */
export interface McpOAuthStatus {
  server: string;
  record_key: string;
  authorized: boolean;
  pending: boolean;
  authorization_url: string;
  flow_status?: string;
  needs_reauth: boolean;
  expires_at: number | null;
  expires_in_seconds: number | null;
  has_access_token: boolean;
  has_refresh_token: boolean;
  token_type: string;
  scope: string;
  invalid_reason: string;
}

export interface McpOAuthAuthorizeResult {
  server: string;
  status: 'pending' | 'authorized' | 'failed' | 'cancelled' | string;
  authorization_url: string;
  message?: string;
  error?: string;
  scope?: string;
  expires_at?: number | null;
}

export function loadMcpOAuthStatus(baseUrl: string, name: string): Promise<McpOAuthStatus> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}/oauth/status`);
}

/** Start one PKCE flow. The caller opens the returned URL in the desktop shell. */
export function startMcpOAuth(baseUrl: string, name: string, options: { scope?: string; timeoutSeconds?: number } = {}): Promise<McpOAuthAuthorizeResult> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}/oauth/authorize`, {
    method: 'POST',
    body: JSON.stringify({ open_browser: false, ...(options.scope ? { scope: options.scope } : {}), ...(options.timeoutSeconds ? { timeout_seconds: options.timeoutSeconds } : {}) }),
  });
}

export function revokeMcpOAuthToken(baseUrl: string, name: string): Promise<{ server: string; revoked: boolean }> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}/oauth/token`, { method: 'DELETE' });
}

export function cancelMcpOAuth(baseUrl: string, name: string): Promise<{ server: string; cancelled: boolean }> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}/oauth/pending`, { method: 'DELETE' });
}

export function removeMcpServer(baseUrl: string, name: string): Promise<{ status: string }> {
  return request(baseUrl, `/api/mcp/servers/${encodeURIComponent(name)}`, { method: 'DELETE' });
}
