import { mockConversations, mockModels, mockProviders, mockReasoningStages, mockTools, streamMockRun } from './mock';
import type { UsageGroup, UsageReport, AgentCapabilityInfo, ApprovalResponse, ConfigurationResponse, ConnectionTestResponse, ConversationCreateRequest, ConversationMessage, ConversationSummary, ConversationUpdate, CustomModelRequest, CustomModelUpdateRequest, CustomTool, CustomCommandInfo, CommandRenderResult, ExternalAgentInfo, ExternalImportScan, ExternalImportResult, InitApplyResult, InitProposal, KeySlotInfo, LspStatus, ModelInfo, ModelTestResponse, ProjectSource, ProjectSources, ProviderState, ReasoningStagesConfig, RewindResult, RunDiagnostics, SandboxStatus, TelegramSettings, WorkspaceVersion, KnowledgeEntry, MCPServerAddRequest, MCPServerInfo, MCPServerListResponse, ModelListResponse, AgentProfile, HookConfig, HookLog, MarketplaceInfo, MarketplacePluginEntry, PluginActionResult, PluginInfo, PluginInstallSnapshot, PluginRegistryVersions, ProcessInfo, PullRequestInfo, Recipe, ResumeRequest, WorktreeInfo, RunChangeFile, RunStartRequest, RuntimeEventEnvelope, RuntimeStreamEvent, SkillInfo, ToolListResponse, WorkspaceEntry, WorkspaceFile, WorkspaceTreemapResult, TaskIndexGroup, TaskIndexGroupList, TaskIndexPage, TaskIndexQuery, TaskIndexTask } from './types';

export interface BackendAdapterOptions {
  baseUrl: string;
  /** Health probe deadline; the window-restore path uses a shorter one. */
  healthTimeoutMs?: number;
  reconnect?: Partial<BackendReconnectPolicy>;
}

/** Exponential backoff shared by run-stream and reattach sockets. */
export interface BackendReconnectPolicy {
  baseDelayMs: number;
  maxDelayMs: number;
  maxAttempts: number;
  /** 0..1; the final delay is `delay * (1 - jitter/2 + random()*jitter)`. */
  jitterRatio: number;
}

export const DEFAULT_RECONNECT_POLICY: BackendReconnectPolicy = {
  baseDelayMs: 1000,
  maxDelayMs: 8000,
  maxAttempts: 5,
  // Deterministic by default: the renderer's existing reconnect tests and
  // UX expect the first retry at 1s. Callers may opt into jitter.
  jitterRatio: 0,
};

/** One backend health observation, kept for the connection badge. */
export interface BackendHealth {
  ok: boolean;
  latencyMs: number;
  checkedAt: number;
  protocol: string | null;
  error: string | null;
}

/**
 * Delay before reconnect attempt N (1-based). Jitter spreads N windows that
 * lost the same backend at the same time; capped by the policy.
 */
export function reconnectDelay(
  attempt: number,
  policy: BackendReconnectPolicy = DEFAULT_RECONNECT_POLICY,
  random: () => number = Math.random,
): number {
  const boundedAttempt = Math.max(1, Math.min(attempt, 16));
  const base = Math.min(policy.maxDelayMs, policy.baseDelayMs * 2 ** (boundedAttempt - 1));
  const jitter = Math.max(0, Math.min(1, policy.jitterRatio));
  const factor = 1 - jitter / 2 + random() * jitter;
  return Math.max(0, Math.min(policy.maxDelayMs, Math.round(base * factor)));
}

/**
 * 后端调用失败。`message` 是给用户看的主文案（中文白话）；`detail` 保留原始英文报错，
 * 由界面收进「详细信息」里展开，不直接糊在错误横幅上。
 */
export class BackendError extends Error {
  readonly detail?: string;
  constructor(message: string, detail?: string) {
    super(message);
    this.name = 'BackendError';
    this.detail = detail;
  }
}

/**
 * Project one task-index row onto the sidebar's conversation summary shape.
 *
 * The index is the sidebar's source of truth for title/flags/time/workspace;
 * fields it does not carry (worktree, permission mode, sandbox) stay unset and
 * the conversation detail endpoints fill them once a task is opened.
 */
export function taskIndexRowToConversation(task: TaskIndexTask): ConversationSummary {
  const archived = task.archived === true || task.task_status === 'archived';
  return {
    id: task.task_id,
    title: task.title || '',
    updated_at: task.updated_at,
    created_at: task.created_at,
    pinned: task.pinned === true,
    archived,
    unread: task.unread === true,
    workspace: task.workspace_identity || task.root_path || null,
    message_count: task.message_count ?? 0,
    preview: task.preview ?? '',
    snippet: task.snippet ?? null,
    task_status: task.task_status ?? (archived ? 'archived' : 'active'),
    provider: task.provider || null,
    mode: task.mode || null,
    model: task.model || null,
    forked_from_task_id: task.forked_from_task_id || null,
    source: 'task-index',
  };
}

export class BackendAdapter {
  readonly baseUrl: string;
  readonly reconnectPolicy: BackendReconnectPolicy;
  private readonly healthTimeoutMs: number;
  private live = false;
  private activeRuns = new Set<string>();
  private mockCancelled = new Set<string>();
  private mockControls = new Map<string, (event: string, data?: Record<string, unknown>) => void>();
  private runSockets = new Map<string, WebSocket>();
  private approvalResolvers = new Map<string, { runId: string; resolve: (choice: 'allow' | 'deny') => void }>();
  /** Agent Runtime protocol version as [major, minor]; [1, 0] for backends that predate the endpoint. */
  private runtimeProtocol: [number, number] | null = null;
  availabilityError: string | null = null;
  /** Last health observation, exposed for the connection badge / diagnostics. */
  lastHealth: BackendHealth | null = null;
  consecutiveHealthFailures = 0;

  constructor(options: BackendAdapterOptions) {
    this.baseUrl = options.baseUrl.replace(/\/$/, '');
    this.healthTimeoutMs = Math.max(100, options.healthTimeoutMs ?? 5000);
    this.reconnectPolicy = {
      ...DEFAULT_RECONNECT_POLICY,
      ...options.reconnect,
    };
    this.reconnectPolicy.baseDelayMs = Math.max(10, this.reconnectPolicy.baseDelayMs);
    this.reconnectPolicy.maxDelayMs = Math.max(this.reconnectPolicy.baseDelayMs, this.reconnectPolicy.maxDelayMs);
    this.reconnectPolicy.maxAttempts = Math.max(1, this.reconnectPolicy.maxAttempts);
  }

  get mode(): 'mock' | 'backend' { return this.live ? 'backend' : 'mock'; }
  get apiBaseUrl(): string { return this.baseUrl; }
  get isLive(): boolean { return this.live; }

  async initialize(timeoutMs = this.healthTimeoutMs): Promise<'mock' | 'backend'> {
    const health = await this.healthProbe(timeoutMs);
    return health.ok ? 'backend' : 'mock';
  }

  /**
   * One bounded /api/health probe. Unlike a 5xx from an ordinary endpoint, a
   * failed probe means the transport is genuinely down, so it flips ``live``
   * to false; a later probe can restore it without rebuilding the adapter.
   */
  async healthProbe(timeoutMs = this.healthTimeoutMs): Promise<BackendHealth> {
    const started = Date.now();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), Math.max(100, timeoutMs));
    let ok = false;
    let error: string | null = null;
    let protocol: string | null = null;
    try {
      const response = await fetch(`${this.baseUrl}/api/health`, { signal: controller.signal });
      ok = response.ok;
      if (!response.ok) error = `Atlas 后端没有响应（HTTP ${response.status}）`;
      try {
        const body = response.ok ? await (response as Response).json() as { protocol_version?: string; agent_runtime?: string } : {};
        protocol = typeof body.protocol_version === 'string' ? body.protocol_version
          : typeof body.agent_runtime === 'string' ? body.agent_runtime : null;
      } catch {
        protocol = null;
      }
    } catch {
      error = '连不上 Atlas 后端，请确认它已经启动';
    } finally {
      clearTimeout(timeout);
    }
    this.live = ok;
    this.availabilityError = ok ? null : (error ?? '连不上 Atlas 后端，请确认它已经启动');
    this.consecutiveHealthFailures = ok ? 0 : this.consecutiveHealthFailures + 1;
    this.lastHealth = {
      ok,
      latencyMs: Date.now() - started,
      checkedAt: Date.now(),
      protocol,
      error: ok ? null : this.availabilityError,
    };
    return this.lastHealth;
  }

  /** Probe and return whether one bounded request can reach the backend. */
  async ensureLive(timeoutMs = 1500): Promise<boolean> {
    if (this.live) return true;
    const health = await this.healthProbe(timeoutMs);
    return health.ok;
  }

  private reconnectDelayFor(attempt: number): number {
    return reconnectDelay(attempt, this.reconnectPolicy);
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}${path}`, {
        ...init,
        headers: { 'Content-Type': 'application/json', ...init?.headers },
      });
    } catch (error) {
      // A caller-supplied abort is not a connectivity failure: keep the
      // adapter online and let the caller drop the stale response.
      if ((error as { name?: string } | null)?.name === 'AbortError') throw error;
      this.live = false;
      this.availabilityError = '连不上 Atlas 后端，请确认它已经启动';
      throw new BackendError('连不上 Atlas 后端，请确认它已经启动', 'network request failed');
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({})) as { detail?: string };
      const detail = typeof body.detail === 'string' && body.detail ? body.detail : undefined;
      // 后端给了 detail 就直接用它（后端消息多为中文）；否则用中文兜底，原始英文留在 detail。
      const message = detail ?? `后端请求失败（HTTP ${response.status}）`;
      if (response.status >= 500) {
        // A 5xx proves the backend is reachable: one failing endpoint (a component still
        // loading in the background) must not flip the whole client into mock mode.
        this.availabilityError = message;
      }
      throw new BackendError(message, detail ? undefined : `Backend request failed (${response.status})`);
    }
    this.availabilityError = null;
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  private hasEventProtocol(): boolean {
    const [major, minor] = this.runtimeProtocol ?? [0, 0];
    return major > 1 || (major === 1 && minor >= 2);
  }

  private async supportsRuntimeProtocol(): Promise<boolean> {
    if (this.runtimeProtocol !== null) return this.hasEventProtocol();
    try {
      const response = await fetch(`${this.baseUrl}/api/runtime/protocol`);
      if (!response.ok) {
        // A failed probe is not proof of a legacy backend; only a successful response
        // may be cached, so a later healthy backend can still enable event runs.
        return false;
      }
      const body = await response.json() as { version?: string };
      // Minor versions only add messages, so any version from 1.2 up speaks the event protocol.
      const [major, minor] = (body.version ?? '').split('.').map((part) => Number.parseInt(part, 10));
      this.runtimeProtocol = Number.isInteger(major) ? [major, Number.isInteger(minor) ? minor : 0] : [1, 0];
      return this.hasEventProtocol();
    } catch {
      // Network failure / unparsable body proves nothing about the backend version. Never
      // cache [1,0] here: a transient outage would otherwise disable runs for the whole
      // session even after the backend comes back.
      return false;
    }
  }

  async getModels(): Promise<ModelListResponse> { return this.live ? this.request('/api/models') : mockModels; }
  async getConfiguration(): Promise<ConfigurationResponse> {
    if (this.live) return this.request('/api/settings/configuration');
    return { ...mockModels, gateway_base_url: this.baseUrl, api_key_configured: false, compression_model: '' };
  }
  async updateConfiguration(gatewayBaseUrl: string, apiKey: string, compressionModel?: string): Promise<ConfigurationResponse> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存 API 配置');
    return this.request('/api/settings/configuration', { method: 'PUT', body: JSON.stringify({ gateway_base_url: gatewayBaseUrl, api_key: apiKey || null, ...(compressionModel !== undefined ? { compression_model: compressionModel } : {}) }) });
  }
  async updateSubagentSettings(enabled: boolean, defaultModel: string, maxConcurrent?: number): Promise<ConfigurationResponse> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存子 Agent 设置');
    return this.request('/api/settings/configuration', { method: 'PUT', body: JSON.stringify({ subagents_enabled: enabled, subagent_default_model: defaultModel, ...(maxConcurrent === undefined ? {} : { subagent_max_concurrent: maxConcurrent }) }) });
  }
  async addCustomModel(model: CustomModelRequest): Promise<ConfigurationResponse> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存自定义模型');
    return this.request('/api/models/custom', { method: 'POST', body: JSON.stringify(model) });
  }

  // -- Provider catalog, provider keys and reasoning stages (C5) ------------

  async getProviders(): Promise<ProviderState[]> { return this.live ? this.request('/api/providers') : mockProviders; }
  async updateProviderConfig(providerId: string, baseUrl: string | null): Promise<void> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存服务商设置');
    await this.request(`/api/providers/${encodeURIComponent(providerId)}/config`, { method: 'PUT', body: JSON.stringify({ base_url: baseUrl }) });
  }
  async addProviderKey(providerId: string, secret: string, label?: string): Promise<{ id: string; label?: string }> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存服务商密钥');
    return this.request(`/api/providers/${encodeURIComponent(providerId)}/keys`, { method: 'POST', body: JSON.stringify({ secret, ...(label ? { label } : {}) }) });
  }
  async listProviderKeys(providerId: string): Promise<KeySlotInfo[]> {
    if (!this.live) return mockProviders.find((provider) => provider.id === providerId)?.keys ?? [];
    return (await this.request<{ keys: KeySlotInfo[] }>(`/api/providers/${encodeURIComponent(providerId)}/keys`)).keys;
  }
  async removeProviderKey(providerId: string, keyId: string): Promise<void> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能删除服务商密钥');
    await this.request(`/api/providers/${encodeURIComponent(providerId)}/keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' });
  }
  async updateCustomModel(modelId: string, patch: CustomModelUpdateRequest): Promise<ModelInfo> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能修改自定义模型');
    return this.request(`/api/models/custom/${encodeURIComponent(modelId)}`, { method: 'PUT', body: JSON.stringify(patch) });
  }
  async deleteCustomModel(modelId: string): Promise<void> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能删除自定义模型');
    await this.request(`/api/models/custom/${encodeURIComponent(modelId)}`, { method: 'DELETE' });
  }
  async getReasoningStages(): Promise<ReasoningStagesConfig> {
    return this.live ? this.request('/api/models/reasoning-stages') : { ...mockReasoningStages };
  }
  async saveReasoningStages(config: ReasoningStagesConfig): Promise<ReasoningStagesConfig> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存思考量分配');
    return this.request('/api/models/reasoning-stages', { method: 'PUT', body: JSON.stringify(config) });
  }
  async testModelById(modelId: string): Promise<ModelTestResponse> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能测试模型连接');
    return this.request('/api/models/test', { method: 'POST', body: JSON.stringify({ model_id: modelId }) });
  }
  async testConnection(model?: string): Promise<ConnectionTestResponse> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能测试模型连接');
    return this.request('/api/settings/test-connection', { method: 'POST', body: JSON.stringify({ model }) });
  }
  async selectModel(model: string): Promise<void> {
    if (this.live) await this.request('/api/models/select', { method: 'POST', body: JSON.stringify({ model }) });
    else mockModels.current = model;
  }
  /**
   * Sidebar task list. `/api/task-index/tasks` is the source of truth; a build
   * with the index unwired, an empty/unbackfilled index, or an older backend
   * falls back to the conversation summaries. A populated index never merges
   * with conversations: the index owns the list's order and flags.
   */
  async getConversations(): Promise<ConversationSummary[]> {
    if (!this.live) return mockConversations;
    // Conversations remain the compatibility truth source; the task index is
    // exposed through getTaskIndex() and used by task-list views when present.
    return this.request('/api/conversations');
  }
  /** One page of the task index with its ZCode list-view query surface. */
  async getTaskIndex(query: TaskIndexQuery = {}): Promise<TaskIndexPage> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能读取任务索引');
    const params = new URLSearchParams();
    if (query.q) params.set('q', query.q);
    params.set('sort_by', query.sortBy ?? 'updated');
    params.set('kind', query.kind ?? 'all');
    if (query.snippet) params.set('snippet', 'true');
    if (query.limit != null) params.set('limit', String(query.limit));
    if (query.cursor) params.set('cursor', query.cursor);
    if (query.workspace) params.set('workspace', query.workspace);
    if (query.archived != null) params.set('archived', String(query.archived));
    if (query.pinned != null) params.set('pinned', String(query.pinned));
    return this.request(`/api/task-index/tasks?${params.toString()}`);
  }
  /** Task groups (stored in the index database), ordered by position. */
  async getTaskGroups(workspace?: string): Promise<TaskIndexGroup[]> {
    if (!this.live) return [];
    const params = new URLSearchParams();
    if (workspace) params.set('workspace', workspace);
    const suffix = params.toString();
    const result = await this.request<TaskIndexGroupList>(`/api/task-index/groups${suffix ? `?${suffix}` : ''}`);
    return Array.isArray(result.items) ? result.items : [];
  }
  async putTaskGroup(group: {
    group_id: string; name?: string; workspace?: string; position?: number; members?: string[];
  }): Promise<TaskIndexGroup> {
    if (!this.live) throw new Error('连接 Atlas 后端后才能保存任务分组');
    const { group_id: groupId, ...body } = group;
    const result = await this.request<{ status: string; group: TaskIndexGroup }>(
      `/api/task-index/groups/${encodeURIComponent(groupId)}`,
      { method: 'PUT', body: JSON.stringify(body) },
    );
    return result.group;
  }
  async deleteTaskGroup(groupId: string): Promise<void> {
    if (!this.live) return;
    await this.request(`/api/task-index/groups/${encodeURIComponent(groupId)}`, { method: 'DELETE' });
  }
  /** Purge one index row (the conversation itself is untouched) and tombstone it. */
  async purgeTaskIndexEntry(taskId: string): Promise<void> {
    if (!this.live) return;
    await this.request(`/api/task-index/tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' });
  }
  async createConversation(title = '新对话', parentConversationId?: string): Promise<ConversationSummary> {
    const request: ConversationCreateRequest = { title, ...(parentConversationId ? { parent_conversation_id: parentConversationId } : {}) };
    if (this.live) return this.request('/api/conversations', { method: 'POST', body: JSON.stringify(request) });
    const conversation = { id: crypto.randomUUID(), title };
    mockConversations.unshift(conversation);
    return conversation;
  }
  /**
   * 消息历史，一页。limit 返回最新的那么多条（后端默认 100、上限 1000），升序输出；
   * beforeId 取这条消息之前的更早一页（同样升序），供向上翻页使用。
   */
  async getMessages(id: string, opts?: { limit?: number; beforeId?: string }): Promise<ConversationMessage[]> {
    if (!this.live) return [];
    const params = new URLSearchParams();
    if (opts?.limit != null) params.set('limit', String(opts.limit));
    if (opts?.beforeId) params.set('before_id', String(opts.beforeId));
    const query = params.toString();
    return this.request(`/api/conversations/${encodeURIComponent(id)}/messages${query ? `?${query}` : ''}`);
  }
  async getConversationBranches(id: string): Promise<Array<{ id: string; parent_session_id?: string | null; title: string; branch_message_id?: string | null }>> {
    return this.live ? this.request(`/api/conversations/${encodeURIComponent(id)}/branches`) : [];
  }
  async getConversationGoal(id: string): Promise<{ output: string; goal: { text: string; status: string; turns_used: number; max_turns: number; subgoals: unknown[] } | null }> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/goal`);
  }
  async runConversationGoalCommand(id: string, command: string): Promise<{ output: string; prompt?: string | null; kickoff?: boolean; goal: { text: string; status: string; turns_used: number; max_turns: number; subgoals: unknown[] } | null }> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/goal`, { method: 'POST', body: JSON.stringify({ command }) });
  }
  async summarizeConversationBranch(id: string): Promise<{ created: boolean; reason?: string; summary?: string }> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/branch-summary`, { method: 'POST' });
  }
  async renameConversation(id: string, title: string): Promise<void> {
    await this.updateConversation(id, { title });
  }
  async updateConversation(id: string, patch: ConversationUpdate): Promise<void> {
    if (this.live) await this.request(`/api/conversations/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(patch) });
  }
  /** Delete this message and everything after it, so an edited version can be sent in its place. */
  async truncateConversation(id: string, fromMessageId: string): Promise<void> {
    await this.request(`/api/conversations/${encodeURIComponent(id)}/truncate`, { method: 'POST', body: JSON.stringify({ from_message_id: fromMessageId }) });
  }
  /** Copy the conversation up to and including this message into a new one. Files on disk are shared, not copied. */
  async forkConversation(id: string, throughMessageId: string, summarize = false): Promise<ConversationSummary> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/fork`, { method: 'POST', body: JSON.stringify({ through_message_id: throughMessageId, ...(summarize ? { summarize: true } : {}) }) });
  }
  async compactConversation(id: string, note = ''): Promise<{ before_tokens: number | null; after_tokens: number | null; summary: string }> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/compact`, {
      method: 'POST', body: JSON.stringify(note.trim() ? { focus_topic: note.trim() } : {}),
    });
  }
  async getRunChanges(runId: string): Promise<RunChangeFile[]> {
    return (await this.request<{ files: RunChangeFile[] }>(`/api/runs/${encodeURIComponent(runId)}/changes`)).files;
  }

  // -- C6: /init 提案、LSP 诊断与服务状态 ------------------------------------

  /** 只读扫描工作区并生成 AGENTS.md 提案（含 unified diff），不落盘。 */
  async initPreview(workspace: string): Promise<InitProposal> {
    return this.request('/api/init/preview', { method: 'POST', body: JSON.stringify({ workspace }) });
  }
  /**
   * 写入 AGENTS.md。冲突检测契约：`expectedExisting` 必须是预览时读到的旧内容——
   * 文件不存在时必须传 null，存在时原样回传 existing_content；磁盘内容一旦对不上，后端以 422 拒绝。
   */
  async initApply(workspace: string, content: string, expectedExisting: string | null): Promise<InitApplyResult> {
    return this.request('/api/init/apply', { method: 'POST', body: JSON.stringify({ workspace, content, expected_existing: expectedExisting }) });
  }
  /** 这次运行改过的文件当前的 LSP 诊断（全新快照，非增量）。 */
  async getRunDiagnostics(runId: string): Promise<RunDiagnostics> {
    return this.request(`/api/runs/${encodeURIComponent(runId)}/diagnostics`);
  }
  /** 逐个探测本机的语言服务是否可用；`hint` 说明缺了什么。 */
  async getLspStatus(workspace: string): Promise<LspStatus> {
    return this.request(`/api/lsp/status?${new URLSearchParams({ workspace })}`);
  }

  async getWorkspaceTree(root: string, path = ''): Promise<WorkspaceEntry[]> {
    return (await this.request<{ entries: WorkspaceEntry[] }>(`/api/workspace/tree?${new URLSearchParams({ root, path })}`)).entries;
  }
  async getWorkspaceTreemap(root: string, maxFiles = 12000): Promise<WorkspaceTreemapResult> {
    return this.request(`/api/workspace/treemap?${new URLSearchParams({ root, max_files: String(maxFiles) })}`);
  }
  async getWorkspaceFile(root: string, path: string): Promise<WorkspaceFile> {
    return this.request(`/api/workspace/file?${new URLSearchParams({ root, path })}`);
  }
  async saveWorkspaceFile(root: string, path: string, content: string, expectedSha256: string): Promise<{ path: string; sha256: string }> {
    return this.request(`/api/workspace/file?${new URLSearchParams({ root, path })}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content, expected_sha256: expectedSha256 }),
    });
  }
  async getWorkspaceRules(root: string): Promise<Array<{ path: string; bytes: number }>> {
    return (await this.request<{ files: Array<{ path: string; bytes: number }> }>(`/api/workspace/rules?${new URLSearchParams({ root })}`)).files;
  }
  async getProcesses(): Promise<ProcessInfo[]> { return this.live ? this.request('/api/processes') : []; }
  async getProcessOutput(id: string, after = 0): Promise<{ output: string; next: number; status: string }> {
    return this.request(`/api/processes/${encodeURIComponent(id)}/output?after=${after}`);
  }
  async killProcess(id: string): Promise<void> {
    await this.request(`/api/processes/${encodeURIComponent(id)}/kill`, { method: 'POST' });
  }
  async duplicateConversation(id: string): Promise<ConversationSummary> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/duplicate`, { method: 'POST' });
  }
  async searchWorkspace(root: string, q: string, limit = 20, signal?: AbortSignal): Promise<Array<{ path: string; name: string; type: string }>> {
    return (await this.request<{ files: Array<{ path: string; name: string; type: string }> }>(`/api/workspace/search?${new URLSearchParams({ root, q, limit: String(limit) })}`, { signal })).files;
  }
  /** URL that streams a workspace file with its real content type (HTML is sandboxed by the backend). */
  rawFileUrl(root: string, path: string): string {
    return `${this.baseUrl}/api/workspace/raw?${new URLSearchParams({ root, path })}`;
  }
  async getBranches(root: string): Promise<{ current: string; branches: string[] }> {
    return this.request(`/api/git/branches?${new URLSearchParams({ root })}`);
  }
  async getWorktree(conversationId: string): Promise<WorktreeInfo> {
    return this.request(`/api/conversations/${encodeURIComponent(conversationId)}/worktree`);
  }
  async mergeWorktree(conversationId: string, strategy: 'merge' | 'squash', message?: string): Promise<unknown> {
    return this.request(`/api/conversations/${encodeURIComponent(conversationId)}/worktree/merge`, { method: 'POST', body: JSON.stringify({ strategy, ...(message ? { message } : {}) }) });
  }
  async removeWorktree(conversationId: string, options: { force?: boolean; keepBranch?: boolean } = {}): Promise<void> {
    const query = new URLSearchParams({ ...(options.force ? { force: 'true' } : {}), ...(options.keepBranch ? { keep_branch: 'true' } : {}) });
    await this.request(`/api/conversations/${encodeURIComponent(conversationId)}/worktree${query.size ? `?${query}` : ''}`, { method: 'DELETE' });
  }
  async getProfiles(): Promise<AgentProfile[]> { return this.live ? (await this.request<{ profiles: AgentProfile[] }>('/api/profiles')).profiles : []; }
  async saveProfile(profile: Partial<AgentProfile> & { name: string }): Promise<AgentProfile> {
    const { id, ...fields } = profile;
    return id ? this.request(`/api/profiles/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(fields) })
      : this.request('/api/profiles', { method: 'POST', body: JSON.stringify(fields) });
  }
  async deleteProfile(id: string): Promise<void> { await this.request(`/api/profiles/${encodeURIComponent(id)}`, { method: 'DELETE' }); }
  async getRecipes(): Promise<Recipe[]> { return this.live ? (await this.request<{ recipes: Recipe[] }>('/api/recipes')).recipes : []; }
  async deleteRecipe(id: string): Promise<void> { await this.request(`/api/recipes/${encodeURIComponent(id)}`, { method: 'DELETE' }); }
  async recipeFromRun(runId: string, name: string): Promise<Recipe> {
    return this.request('/api/recipes/from-run', { method: 'POST', body: JSON.stringify({ run_id: runId, name }) });
  }
  async renderRecipe(id: string, params: Record<string, string>): Promise<{ prompt: string; active_skills?: string[]; mode?: 'act' | 'plan'; workspace?: string | null; profile_id?: string | null }> {
    return this.request(`/api/recipes/${encodeURIComponent(id)}/render`, { method: 'POST', body: JSON.stringify({ params }) });
  }
  async cancelSubtask(runId: string, subtaskId: string): Promise<void> {
    await this.request(`/api/runs/${encodeURIComponent(runId)}/subtasks/${encodeURIComponent(subtaskId)}/cancel`, { method: 'POST' });
  }
  async updateGoal(id: string, patch: Record<string, unknown>): Promise<unknown> {
    return this.request(`/api/goals/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(patch) });
  }
  async setGoalPaused(id: string, paused: boolean): Promise<unknown> {
    return this.request(`/api/goals/${encodeURIComponent(id)}/${paused ? 'pause' : 'resume'}`, { method: 'POST' });
  }
  async getSshHosts(): Promise<Array<{ alias: string; hostname?: string; user?: string }>> {
    return this.live ? (await this.request<{ hosts: Array<{ alias: string; hostname?: string; user?: string }> }>('/api/ssh/hosts')).hosts : [];
  }
  async testSsh(host: string): Promise<{ ok: boolean; os: string | null; detail: string }> {
    return this.request('/api/ssh/test', { method: 'POST', body: JSON.stringify({ host }) });
  }
  async getPullRequest(root: string): Promise<PullRequestInfo | null> {
    return (await this.request<{ pr: PullRequestInfo | null }>(`/api/git/pr?${new URLSearchParams({ root })}`)).pr;
  }
  async createPullRequest(root: string, title: string, body: string, draft = false): Promise<PullRequestInfo> {
    const result = await this.request<{ pr?: PullRequestInfo } & Partial<PullRequestInfo>>('/api/git/pr', { method: 'POST', body: JSON.stringify({ root, title, body, draft }) });
    return (result.pr ?? result) as PullRequestInfo;
  }
  async getCheckLog(root: string, checkName: string): Promise<string> {
    const result = await this.request<{ log?: string; text?: string } | string>(`/api/git/pr/checks/${encodeURIComponent(checkName)}/log?${new URLSearchParams({ root })}`);
    return typeof result === 'string' ? result : result.log ?? result.text ?? '';
  }
  async getExternalAgents(): Promise<ExternalAgentInfo[]> {
    return this.live ? (await this.request<{ agents: ExternalAgentInfo[] }>('/api/agents/external')).agents : [];
  }
  async getSandboxStatus(): Promise<SandboxStatus> {
    return this.live ? this.request('/api/sandbox/status') : { docker: { available: false, version: null, detail: '' } };
  }
  /** Static HTML rendering of a .docx / .xlsx / .pptx / .xls, served sandboxed with no scripts. */
  officePreviewUrl(root: string, path: string): string {
    return `${this.baseUrl}/api/workspace/preview?${new URLSearchParams({ root, path })}`;
  }
  async getFileHistory(root: string, path: string): Promise<WorkspaceVersion[]> {
    return (await this.request<{ versions: WorkspaceVersion[] }>(`/api/workspace/history?${new URLSearchParams({ root, path })}`)).versions;
  }
  async getVersionContent(root: string, path: string, version: string): Promise<WorkspaceFile> {
    return this.request(`/api/workspace/history/content?${new URLSearchParams({ root, path, version })}`);
  }
  async restoreVersion(root: string, path: string, version: string): Promise<{ restored: boolean; checkpoint_id: string }> {
    return this.request('/api/workspace/history/restore', { method: 'POST', body: JSON.stringify({ root, path, version }) });
  }
  /** Remove a message and everything after it; `files` also puts back what those runs changed. */
  async rewindConversation(id: string, messageId: string, files: boolean): Promise<RewindResult> {
    return this.request(`/api/conversations/${encodeURIComponent(id)}/rewind`, { method: 'POST', body: JSON.stringify({ message_id: messageId, files }) });
  }
  async redoRewind(id: string, rewindId: string): Promise<void> {
    await this.request(`/api/conversations/${encodeURIComponent(id)}/rewind/${encodeURIComponent(rewindId)}/redo`, { method: 'POST', body: '{}' });
  }
  async getCustomTools(): Promise<CustomTool[]> { return this.live ? (await this.request<{ tools: CustomTool[] }>('/api/custom-tools')).tools : []; }
  async saveCustomTool(tool: CustomTool & { script_name?: string; script?: string }, isNew: boolean): Promise<CustomTool> {
    return isNew ? this.request('/api/custom-tools', { method: 'POST', body: JSON.stringify(tool) })
      : this.request(`/api/custom-tools/${encodeURIComponent(tool.id)}`, { method: 'PUT', body: JSON.stringify(tool) });
  }
  async deleteCustomTool(id: string): Promise<void> { await this.request(`/api/custom-tools/${encodeURIComponent(id)}`, { method: 'DELETE' }); }
  async testCustomTool(id: string, args: Record<string, unknown>): Promise<{ result?: unknown; stderr?: string; exit_code?: number; is_error?: boolean; error?: string; truncated?: boolean }> {
    return this.request(`/api/custom-tools/${encodeURIComponent(id)}/test`, { method: 'POST', body: JSON.stringify({ arguments: args }) });
  }
  /** Token usage and estimated cost from the backend ledger; `from` / `to` are ISO dates (to is exclusive). */
  async getUsage(groupBy: UsageGroup, from?: string, to?: string, model?: string): Promise<UsageReport> {
    const empty: UsageReport = { rows: [], totals: { runs: 0, input_tokens: 0, output_tokens: 0, cached_input_tokens: 0, cache_hit_rate: null, est_cost: 0 } };
    if (!this.live) return empty;
    const query = new URLSearchParams({ group_by: groupBy, ...(from ? { from } : {}), ...(to ? { to } : {}), ...(model ? { model } : {}) });
    return this.request(`/api/usage?${query}`);
  }
  async getTelegram(): Promise<TelegramSettings> { return this.request('/api/channels/telegram'); }
  async saveTelegram(patch: Partial<Omit<TelegramSettings, 'bot_token_set'>> & { bot_token?: string }): Promise<TelegramSettings> {
    return this.request('/api/channels/telegram', { method: 'PUT', body: JSON.stringify(patch) });
  }
  async testTelegram(): Promise<{ username: string }> { return this.request('/api/channels/telegram/test', { method: 'POST', body: '{}' }); }
  async getProjectSources(projectId: string): Promise<ProjectSources> { return this.request(`/api/projects/${encodeURIComponent(projectId)}/sources`); }
  async setProjectInstructions(projectId: string, instructions: string): Promise<void> {
    await this.request(`/api/projects/${encodeURIComponent(projectId)}/sources/instructions`, { method: 'PUT', body: JSON.stringify({ instructions }) });
  }
  async addProjectSource(projectId: string, source: { kind: ProjectSource['kind']; title?: string; path?: string; url?: string; text?: string }): Promise<ProjectSource> {
    return this.request(`/api/projects/${encodeURIComponent(projectId)}/sources`, { method: 'POST', body: JSON.stringify(source) });
  }
  async deleteProjectSource(projectId: string, sourceId: string): Promise<void> {
    await this.request(`/api/projects/${encodeURIComponent(projectId)}/sources/${encodeURIComponent(sourceId)}`, { method: 'DELETE' });
  }
  async refreshProjectSource(projectId: string, sourceId: string): Promise<void> {
    await this.request(`/api/projects/${encodeURIComponent(projectId)}/sources/${encodeURIComponent(sourceId)}/refresh`, { method: 'POST', body: '{}' });
  }
  async getHooks(workspace?: string): Promise<{ hooks: HookConfig[]; logs: HookLog[] }> {
    if (!this.live) return { hooks: [], logs: [] };
    const query = workspace ? `?${new URLSearchParams({ workspace })}` : '';
    return this.request<{ hooks: HookConfig[]; logs: HookLog[] }>(`/api/hooks${query}`);
  }
  async saveHook(hook: HookConfig, isNew: boolean): Promise<HookConfig> {
    return isNew ? this.request('/api/hooks', { method: 'POST', body: JSON.stringify(hook) })
      : this.request(`/api/hooks/${encodeURIComponent(hook.id)}`, { method: 'PUT', body: JSON.stringify(hook) });
  }
  /** Works for Atlas hooks and read-only Claude/plugin hook groups; the choice is stored as an override. */
  async setHookEnabled(id: string, enabled: boolean, workspace?: string): Promise<HookConfig> {
    return this.request(`/api/hooks/${encodeURIComponent(id)}/enabled`, { method: 'POST', body: JSON.stringify({ enabled, ...(workspace ? { workspace } : {}) }) });
  }
  async deleteHook(id: string): Promise<void> { await this.request(`/api/hooks/${encodeURIComponent(id)}`, { method: 'DELETE' }); }
  async testHook(id: string, workspace?: string): Promise<HookLog> {
    const query = workspace ? `?${new URLSearchParams({ workspace })}` : '';
    return this.request(`/api/hooks/${encodeURIComponent(id)}/test${query}`, { method: 'POST' });
  }

  // -- Plugins & marketplaces ----------------------------------------------

  async getPlugins(): Promise<PluginInfo[]> { return this.live ? (await this.request<{ plugins: PluginInfo[] }>('/api/plugins')).plugins : []; }
  /** Install from a local directory that holds plugin components (plugin.json etc.). */
  async installPluginLocal(path: string): Promise<PluginActionResult> {
    return this.request('/api/plugins/install-local', { method: 'POST', body: JSON.stringify({ path }) });
  }
  /** Install from a local directory, git URL or `owner/repo`; a marketplace source registers the marketplace. */
  async installPlugin(source: string, name?: string, ref?: string): Promise<PluginActionResult> {
    return this.request('/api/plugins/install', { method: 'POST', body: JSON.stringify({ source, ...(name ? { name } : {}), ...(ref ? { ref } : {}) }) });
  }
  async updatePlugin(name: string): Promise<PluginActionResult> {
    return this.request(`/api/plugins/${encodeURIComponent(name)}/update`, { method: 'POST' });
  }
  async uninstallPlugin(name: string): Promise<PluginActionResult> {
    return this.request(`/api/plugins/${encodeURIComponent(name)}`, { method: 'DELETE' });
  }
  async setPluginEnabled(name: string, enabled: boolean): Promise<PluginActionResult> {
    return this.request(`/api/plugins/${encodeURIComponent(name)}/enabled`, { method: 'POST', body: JSON.stringify({ enabled }) });
  }
  async getMarketplaces(): Promise<MarketplaceInfo[]> {
    return this.live ? (await this.request<{ marketplaces: MarketplaceInfo[] }>('/api/plugin-marketplaces')).marketplaces : [];
  }
  async addMarketplace(source: string, name?: string, ref?: string): Promise<{ name: string; path: string; plugins: number }> {
    return this.request('/api/plugin-marketplaces', { method: 'POST', body: JSON.stringify({ source, ...(name ? { name } : {}), ...(ref ? { ref } : {}) }) });
  }
  async getMarketplacePlugins(name: string): Promise<MarketplacePluginEntry[]> {
    return (await this.request<{ plugins: MarketplacePluginEntry[] }>(`/api/plugin-marketplaces/${encodeURIComponent(name)}/plugins`)).plugins;
  }
  async installMarketplacePlugin(marketplace: string, plugin: string): Promise<PluginActionResult> {
    return this.request(`/api/plugin-marketplaces/${encodeURIComponent(marketplace)}/install`, { method: 'POST', body: JSON.stringify({ plugin }) });
  }

  // -- Plugin versions ------------------------------------------------------

  /**
   * Read a registry packument through the backend: the installed version, the
   * published versions newer than it, and the peerDependencies/deprecated/dsh
   * facts of one target version. The backend applies the same registry plan as
   * an install; `fallbackRegistries` are the public alternatives a request may
   * use and are never contacted by this client.
   */
  async getPluginRegistryVersions(
    name: string, registry: string, installed: string,
    options: { version?: string; fallbackRegistries?: string[] } = {},
  ): Promise<PluginRegistryVersions> {
    const query = new URLSearchParams({ name, registry, installed });
    if (options.version) query.set('version', options.version);
    for (const fallback of options.fallbackRegistries ?? []) query.append('fallbackRegistries', fallback);
    return this.request(`/api/plugins/registry/versions?${query.toString()}`);
  }

  /** Start a cancellable npm install of one package version through the backend installer. */
  async installPluginVersion(
    name: string, version: string,
    options: { registry?: string; fallbackRegistries?: string[]; requestId?: string } = {},
  ): Promise<PluginInstallSnapshot> {
    const source = `${name}@${version}`;
    return this.request('/api/plugins/install', {
      method: 'POST',
      body: JSON.stringify({
        source, sourceType: 'npm', requestId: options.requestId,
        ...(options.registry ? { registry: options.registry } : {}),
        ...(options.fallbackRegistries?.length ? { fallbackRegistries: options.fallbackRegistries } : {}),
      }),
    });
  }

  /** Wait for one install operation (backend supplies its own wait); returns the current snapshot. */
  async waitPluginInstall(requestId: string, waitMs = 1000, signal?: AbortSignal): Promise<PluginInstallSnapshot> {
    return this.request(
      `/api/plugins/install/${encodeURIComponent(requestId)}?wait_ms=${encodeURIComponent(String(waitMs))}`,
      signal ? { signal } : undefined,
    );
  }

  /** Read one install snapshot without waiting; the entry used after polling times out. */
  async getPluginInstall(requestId: string): Promise<PluginInstallSnapshot> {
    return this.request(`/api/plugins/install/${encodeURIComponent(requestId)}?wait_ms=0`);
  }

  async cancelPluginInstall(requestId: string): Promise<PluginInstallSnapshot> {
    return this.request(`/api/plugins/install/${encodeURIComponent(requestId)}/cancel`, { method: 'POST' });
  }

  /** Allow one blocked dependency build script for the rest of the install request. */
  async grantPluginScriptApproval(requestId: string, packageName: string, days = 30): Promise<{ status: string }> {
    return this.request('/api/plugins/script-approvals', {
      method: 'POST', body: JSON.stringify({ requestId, packageName, days }),
    });
  }

  // -- Custom commands & external import -----------------------------------

  /** User-defined commands (Markdown commands and exported recipes) for a workspace; omit for user-level only. */
  async getCommands(workspace?: string): Promise<CustomCommandInfo[]> {
    if (!this.live) return [];
    const query = workspace ? `?${new URLSearchParams({ workspace })}` : '';
    return (await this.request<{ commands: CustomCommandInfo[] }>(`/api/commands${query}`)).commands;
  }
  async renderCommand(id: string, args: string, workspace?: string): Promise<CommandRenderResult> {
    return this.request('/api/commands/render', { method: 'POST', body: JSON.stringify({ id, arguments: args, ...(workspace ? { workspace } : {}) }) });
  }
  /** Read-only scan of another agent's config; pass `source: 'claude' | 'codex'`. */
  async scanExternalImport(source: string, workspace?: string): Promise<ExternalImportScan> {
    const query = new URLSearchParams({ source, ...(workspace ? { workspace } : {}) });
    return this.request(`/api/import/external/scan?${query}`);
  }
  /** `items` are the scanned items the user approved; source directories are never modified. */
  async importExternal(source: string, items: ExternalImportScan['items'], workspace?: string): Promise<ExternalImportResult> {
    return this.request('/api/import/external', { method: 'POST', body: JSON.stringify({ source, items, ...(workspace ? { workspace } : {}) }) });
  }
  /** WebSocket URL for an interactive PowerShell in `cwd`. */
  terminalUrl(cwd: string): string {
    return `${this.baseUrl.replace(/^http/, 'ws')}/ws/terminal?${new URLSearchParams({ cwd })}`;
  }
  async deleteConversation(id: string): Promise<void> {
    if (this.live) await this.request(`/api/conversations/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }
  async getTools(): Promise<ToolListResponse> { return this.live ? this.request('/api/tools') : mockTools; }
  async getSkills(): Promise<SkillInfo[]> { return this.live ? (await this.request<{ skills: SkillInfo[] }>('/api/skills')).skills : []; }
  async getAgentCapabilities(): Promise<AgentCapabilityInfo[]> { return this.live ? (await this.request<{ capabilities: AgentCapabilityInfo[] }>('/api/agent/capabilities')).capabilities : []; }
  async search(query: string): Promise<unknown[]> {
    return this.live ? this.request(`/api/search?q=${encodeURIComponent(query)}`) : [];
  }

  // -- Knowledge Base -------------------------------------------------------

  async getKnowledge(category?: string, limit = 50): Promise<KnowledgeEntry[]> {
    if (!this.live) return [];
    const params = new URLSearchParams();
    if (category) params.set('category', category);
    params.set('limit', String(limit));
    return this.request(`/api/knowledge?${params}`);
  }

  async addKnowledge(entry: Pick<KnowledgeEntry, 'content' | 'source' | 'category'> & { metadata?: Record<string, unknown> }): Promise<KnowledgeEntry> {
    if (!this.live) return { id: crypto.randomUUID(), content: entry.content, source: entry.source ?? '', category: entry.category ?? 'general' };
    return this.request('/api/knowledge', { method: 'POST', body: JSON.stringify(entry) });
  }

  async searchKnowledge(query: string, category?: string, limit = 10): Promise<KnowledgeEntry[]> {
    if (!this.live) return [];
    const params = new URLSearchParams({ q: query });
    if (category) params.set('category', category);
    params.set('limit', String(limit));
    return this.request(`/api/knowledge/search?${params}`);
  }

  async deleteKnowledge(id: string): Promise<void> {
    if (this.live) await this.request(`/api/knowledge/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  // -- MCP Server Management ------------------------------------------------

  async getMCPServers(): Promise<MCPServerListResponse> {
    if (!this.live) return { servers: [] };
    return this.request('/api/mcp/servers');
  }

  async addMCPServer(req: MCPServerAddRequest): Promise<MCPServerInfo> {
    return this.request('/api/mcp/servers', { method: 'POST', body: JSON.stringify(req) });
  }

  async removeMCPServer(name: string): Promise<void> {
    if (this.live) await this.request(`/api/mcp/servers/${encodeURIComponent(name)}`, { method: 'DELETE' });
  }

  async restartMCPServer(name: string): Promise<MCPServerInfo> {
    return this.request(`/api/mcp/servers/${encodeURIComponent(name)}/restart`, { method: 'POST' });
  }

  private async repairRunEventGap(
    runId: string,
    afterSequence: number,
    onEvent: (event: RuntimeStreamEvent) => void,
  ): Promise<{ cursor: number; terminal: boolean }> {
    let cursor = afterSequence;
    let highWater = cursor;
    let terminal = false;
    for (;;) {
      const page = await this.request<{ events: RuntimeStreamEvent[]; next_cursor: number; cursor: number; has_more: boolean }>(
        `/api/runtime/runs/${encodeURIComponent(runId)}/events?after_sequence=${cursor}&limit=200`,
      );
      highWater = Math.max(highWater, page.cursor);
      for (const event of page.events) {
        if (event.run_id !== runId || event.sequence !== cursor + 1) throw new BackendError('实时事件页不连续，无法安全恢复', 'Run event page has a sequence gap');
        cursor = event.sequence;
        onEvent(event);
        terminal ||= ['run.completed', 'run.failed', 'run.cancelled'].includes(event.event);
      }
      if (!page.has_more || cursor >= highWater) return { cursor, terminal };
      if (page.next_cursor <= cursor - page.events.length) throw new BackendError('实时事件页游标没有前进', 'Run event page cursor did not advance');
    }
  }

  async startRun(request: RunStartRequest, onEvent: (event: RuntimeStreamEvent) => void, shouldPause: () => boolean = () => false, maxReconnectAttempts?: number): Promise<void> {
    if (this.activeRuns.has(request.run_id)) throw new BackendError('这个任务已经在运行了，等它结束或先停止再发', `Run ${request.run_id} is already active`);
    this.activeRuns.add(request.run_id);
    try {
      await this.startRunInternal(request, onEvent, shouldPause, maxReconnectAttempts ?? this.reconnectPolicy.maxAttempts);
    } finally {
      this.activeRuns.delete(request.run_id);
    }
  }

  private async startRunInternal(request: RunStartRequest, onEvent: (event: RuntimeStreamEvent) => void, shouldPause: () => boolean, maxReconnectAttempts: number): Promise<void> {
    if (!this.live) await this.initialize(3000);
    // The desktop app must never answer with the mock runtime: a run that looks real but never
    // reached the backend (BOOT-1 review). Mock stays available for the browser-only preview.
    if (!this.live && typeof window !== 'undefined' && 'atlasDesktop' in window) {
      throw new BackendError(this.availabilityError ?? '连不上 Atlas 后端，请确认它已经启动', 'Backend unavailable; mock runtime is disabled in the desktop app');
    }
    if (!this.live) {
      this.mockCancelled.delete(request.run_id);
      try {
        await streamMockRun(request, onEvent, shouldPause, () => this.mockCancelled.has(request.run_id), (eventId) => new Promise((resolve) => this.approvalResolvers.set(eventId, { runId: request.run_id, resolve })), (send) => this.mockControls.set(request.run_id, send));
      } finally {
        this.mockControls.delete(request.run_id);
        this.mockCancelled.delete(request.run_id);
        for (const [eventId, pending] of this.approvalResolvers) if (pending.runId === request.run_id) this.approvalResolvers.delete(eventId);
      }
      return;
    }

    const supportsReplay = await this.supportsRuntimeProtocol();
    if (!supportsReplay) throw new BackendError('这台电脑上的 Atlas 后端版本太旧，请把后端升级到 Agent Runtime 1.2 以上再试', 'Backend Agent Runtime 1.2 is required for event runs and approvals');
    const cursorKey = `atlas.runtime.cursor.${request.run_id}`;
    let lastSequence = Number(localStorage.getItem(cursorKey) ?? 0) || 0;
    let retries = 0;
    let terminal = false;
    let repairSequenceGap = false;
    const connect = (resume: boolean): Promise<void> => new Promise((resolve, reject) => {
      const path = '/ws/chat';
      const socket = new WebSocket(`${this.baseUrl.replace(/^http/, 'ws')}${path}`);
      this.runSockets.set(request.run_id, socket);
      let opened = false;
      let settled = false;
      const finish = (error?: Error) => {
        if (settled) return;
        settled = true;
        if (this.runSockets.get(request.run_id) === socket) this.runSockets.delete(request.run_id);
        if (error) reject(error); else resolve();
      };
      socket.addEventListener('open', () => {
        opened = true;
        const wireRequest: RunStartRequest | ResumeRequest = resume
          ? { type: 'resume', run_id: request.run_id, after_sequence: lastSequence }
          : request;
        socket.send(JSON.stringify(wireRequest));
      }, { once: true });
      socket.addEventListener('message', (message) => {
        let event: RuntimeStreamEvent;
        try { event = JSON.parse(String(message.data)) as RuntimeStreamEvent; } catch { return; }
        // protocol.error is not an agent_event, but dropping it silently was exactly the
        // bug: the UI showed nothing when the backend rejected our outbound frame.
        if ((event as unknown as { type?: string }).type === 'protocol.error') {
          onEvent(event);
          return;
        }
        if ((event as unknown as { type?: string; control?: string }).control === 'resync_required') {
          // The hub explicitly tells this subscriber that an event frame was
          // lost. Rebuild from the last contiguous cursor before reconnecting.
          repairSequenceGap = true;
          socket.close(4000, 'Resync required');
          return;
        }
        if ('type' in event && event.type === 'agent_event') {
          const runtimeEvent = event as RuntimeEventEnvelope;
          if (runtimeEvent.run_id !== request.run_id || !Number.isInteger(runtimeEvent.sequence) || runtimeEvent.sequence <= lastSequence) return;
          // A frame can arrive after a transient transport loss while the replay
          // connection is still being established. Reopen from the last contiguous
          // cursor so the server replays the missing page before later events.
          if (runtimeEvent.sequence !== lastSequence + 1) {
            repairSequenceGap = true;
            socket.close(4000, 'Repair event sequence gap');
            return;
          }
          lastSequence = runtimeEvent.sequence;
          retries = 0;
          localStorage.setItem(cursorKey, String(lastSequence));
          onEvent(runtimeEvent);
          if (['run.completed', 'run.failed', 'run.cancelled'].includes(runtimeEvent.event)) {
            terminal = true; socket.close(1000, 'Run complete'); finish();
          }
          return;
        }
        return;
      });
      socket.addEventListener('error', () => {
        if (!opened) finish(new BackendError('连不上后端的任务通道', 'WebSocket connection failed'));
      });
      socket.addEventListener('close', () => {
        if (this.runSockets.get(request.run_id) === socket) this.runSockets.delete(request.run_id);
        if (settled) return;
        if (terminal || this.mockCancelled.has(request.run_id)) { finish(); return; }
        if (!opened) { finish(new BackendError('任务还没开始，连接就断开了', 'WebSocket closed before the run started')); return; }
        if (!supportsReplay) { finish(new BackendError('连接中断，这个后端不支持断线续跑', 'Connection lost; this backend does not support run event replay')); return; }
        if (retries >= maxReconnectAttempts) { finish(new BackendError('连接断了好几次都没能恢复，这次任务中断了', 'Run disconnected; reconnect limit reached')); return; }
        retries += 1;
        window.setTimeout(() => { void (async () => {
          if (repairSequenceGap) {
            repairSequenceGap = false;
            const repaired = await this.repairRunEventGap(request.run_id, lastSequence, onEvent);
            lastSequence = repaired.cursor;
            localStorage.setItem(cursorKey, String(lastSequence));
            if (repaired.terminal) { terminal = true; finish(); return; }
          }
          await connect(true);
        })().then(() => finish(), (error: Error) => {
          if (retries < maxReconnectAttempts && !terminal && !this.mockCancelled.has(request.run_id)) {
            window.setTimeout(() => { void connect(true).then(() => finish(), finish); }, this.reconnectDelayFor(retries));
          } else finish(error);
        }); }, this.reconnectDelayFor(retries));
      }, { once: true });
    });
    try { await connect(lastSequence > 0); }
    catch (error) {
      // 英文原始报错留在 detail 里；这里用它判断连接类故障，主文案已是中文。
      const raw = error instanceof BackendError ? (error.detail ?? error.message) : error instanceof Error ? error.message : 'Backend run connection failed';
      this.availabilityError = error instanceof Error ? error.message : raw;
      if (/WebSocket|Connection lost|Run disconnected/.test(raw)) this.live = false;
      throw error;
    }
    finally {
      if (terminal) localStorage.removeItem(cursorKey);
      this.mockControls.delete(request.run_id);
    }
  }

  respondToApproval(runId: string, response: ApprovalResponse): void {
    const pending = this.approvalResolvers.get(response.event_id);
    if (pending) {
      this.approvalResolvers.delete(response.event_id);
      pending.resolve(response.choice === 'deny' ? 'deny' : 'allow');
      return;
    }
    const socket = this.runSockets.get(runId);
    if (!socket || socket.readyState !== WebSocket.OPEN) throw new BackendError('和后端的连接已断开，这条操作没能送达', 'Agent Runtime socket is not connected');
    socket.send(JSON.stringify(response));
  }

  /** Send a client message on the socket of a live run (protocol 1.3 steer, input and plan replies). */
  private sendOnRun(runId: string, message: Record<string, unknown>): void {
    const socket = this.runSockets.get(runId);
    if (!socket || socket.readyState !== WebSocket.OPEN) throw new BackendError('和后端的连接已断开，这条操作没能送达', 'Agent Runtime socket is not connected');
    socket.send(JSON.stringify(message));
  }

  /** Add an instruction to a running run; it reaches the model before its next turn. */
  steerRun(runId: string, content: string, eventId: string, immediate = false): void {
    this.sendOnRun(runId, { type: 'run.steer', run_id: runId, content, event_id: eventId, immediate });
  }

  /** Add an instruction directly to a running delegated subtask. */
  steerSubtask(runId: string, subtaskId: string, text: string, eventId: string): void {
    this.sendOnRun(runId, { type: 'subtask.message', run_id: runId, subtask_id: subtaskId, text, event_id: eventId });
  }

  /** Runs the backend still holds as running or waiting (input/approval/plan), per conversation. */
  async liveBackendRuns(): Promise<Array<{ conversation_id: string; run_id: string; status: string; waiting_for: string | null }>> {
    if (!this.live) return [];
    const result = await this.request<{ items: Array<{ conversation_id: string; run_id: string; status: string; waiting_for: string | null }> }>('/api/conversation-activity');
    return (result.items ?? []).filter((item) => item.status === 'running' || item.status === 'waiting');
  }

  /**
   * Re-attach to a run that is still alive on the backend after the renderer lost it (page reload,
   * reopened window) and replay all of its events, so pending question/approval cards come back and
   * can be answered. Registers the socket so respondToInput/approve reach this run.
   */
  async attachRun(runId: string, onEvent: (event: RuntimeStreamEvent) => void): Promise<void> {
    if (!this.live) await this.initialize(3000);
    if (!this.live || this.runSockets.has(runId)) return;
    const cursorKey = `atlas.runtime.cursor.${runId}`;
    // A renderer reattachment starts with an empty projection. Replay from the header so it can
    // reconstruct the complete run baseline; the persisted cursor is only diagnostic in that case.
    let lastSequence = 0;
    let retries = 0;
    let terminal = false;
    let firstConnect = true;
    let repairSequenceGap = false;
    const connect = (): Promise<void> => new Promise<void>((resolve, reject) => {
      const socket = new WebSocket(`${this.baseUrl.replace(/^http/, 'ws')}/ws/chat`);
      this.runSockets.set(runId, socket);
      let opened = false;
      let settled = false;
      const finish = (error?: Error) => {
        if (settled) return;
        settled = true;
        if (this.runSockets.get(runId) === socket) this.runSockets.delete(runId);
        if (error) reject(error); else resolve();
      };
      socket.addEventListener('open', () => {
        opened = true;
        socket.send(JSON.stringify({ type: 'resume', run_id: runId, after_sequence: firstConnect ? 0 : lastSequence }));
        firstConnect = false;
      }, { once: true });
      socket.addEventListener('message', (message) => {
        let event: RuntimeStreamEvent;
        try { event = JSON.parse(String(message.data)) as RuntimeStreamEvent; } catch { return; }
        if ((event as unknown as { type?: string }).type === 'protocol.error') {
          onEvent(event);
          return;
        }
        if ((event as unknown as { type?: string; control?: string }).control === 'resync_required') {
          repairSequenceGap = true;
          socket.close(4000, 'Resync required');
          return;
        }
        if (!('type' in event) || event.type !== 'agent_event') return;
        const runtimeEvent = event as RuntimeEventEnvelope;
        if (runtimeEvent.run_id !== runId || !Number.isInteger(runtimeEvent.sequence) || runtimeEvent.sequence <= lastSequence) return;
        if (runtimeEvent.sequence !== lastSequence + 1) {
          repairSequenceGap = true;
          socket.close(4000, 'Repair event sequence gap');
          return;
        }
        lastSequence = runtimeEvent.sequence;
        localStorage.setItem(cursorKey, String(lastSequence));
        onEvent(runtimeEvent);
        retries = 0;
        if (['run.completed', 'run.failed', 'run.cancelled'].includes(runtimeEvent.event)) {
          terminal = true;
          socket.close(1000, 'Run complete');
          finish();
        }
      });
      socket.addEventListener('error', () => {
        if (!opened) finish(new BackendError('连不上后端的任务通道', 'WebSocket connection failed'));
      });
      socket.addEventListener('close', () => {
        if (this.runSockets.get(runId) === socket) this.runSockets.delete(runId);
        if (settled) return;
        if (terminal) { finish(); return; }
        if (!opened) { finish(new BackendError('任务恢复通道连接失败', 'Run follow socket failed before opening')); return; }
        retries += 1;
        if (retries > this.reconnectPolicy.maxAttempts) {
          finish(new BackendError('连接断了好几次都没能恢复，这个任务的跟随已停止', 'Run follow reconnect limit reached'));
          return;
        }
        window.setTimeout(() => { void (async () => {
          if (repairSequenceGap) {
            repairSequenceGap = false;
            const repaired = await this.repairRunEventGap(runId, lastSequence, onEvent);
            lastSequence = repaired.cursor;
            localStorage.setItem(cursorKey, String(lastSequence));
            if (repaired.terminal) { terminal = true; finish(); return; }
          }
          await connect();
        })().then(() => finish(), finish); }, this.reconnectDelayFor(retries));
      }, { once: true });
    });
    try {
      await connect();
    } catch (error) {
      // A failed follow leaves no resumable socket: drop the diagnostic cursor so stale
      // keys cannot accumulate in localStorage across reattachments.
      localStorage.removeItem(cursorKey);
      throw error;
    } finally {
      if (terminal) localStorage.removeItem(cursorKey);
    }
  }

  /**
   * Window-restart recovery: find runs the backend still holds and start
   * following each one. The follow sockets are registered synchronously, so a
   * caller can immediately answer approvals/questions that replay; errors are
   * reported per run and never abort the others.
   */
  async restoreLiveRuns(
    onEvent: (event: RuntimeStreamEvent) => void,
    options: { conversationId?: string; onError?: (runId: string, error: unknown) => void } = {},
  ): Promise<{ runIds: string[] }> {
    if (!(await this.ensureLive(2000))) return { runIds: [] };
    const runs = await this.liveBackendRuns();
    const selected = runs
      .filter((run) => !options.conversationId || run.conversation_id === options.conversationId)
      .filter((run) => !this.runSockets.has(run.run_id));
    for (const run of selected) {
      void this.attachRun(run.run_id, onEvent).catch((error: unknown) => options.onError?.(run.run_id, error));
    }
    return { runIds: selected.map((run) => run.run_id) };
  }

  respondToInput(runId: string, eventId: string, text: string): void {
    this.sendOnRun(runId, { type: 'input.response', event_id: eventId, text });
  }

  /** Answer rules.trust_required: whether this directory's AGENTS.md etc. may be loaded. */
  trustRules(runId: string, eventId: string, trust: boolean): void {
    this.sendOnRun(runId, { type: 'rules.trust', run_id: runId, event_id: eventId, trust });
  }

  approvePlan(runId: string, eventId: string, edits = ''): void {
    this.sendOnRun(runId, { type: 'run.plan.approve', run_id: runId, event_id: eventId, edits });
  }

  cancelRun(runId: string): void {
    this.mockCancelled.add(runId);
    if (!this.live) {
      for (const [eventId, pending] of this.approvalResolvers) {
        if (pending.runId === runId) { this.approvalResolvers.delete(eventId); pending.resolve('deny'); }
      }
      return;
    }
    const socket = this.runSockets.get(runId);
    if (socket?.readyState !== WebSocket.OPEN) throw new BackendError('和后端的连接已断开，停止请求没能送达', 'Agent Runtime socket is not connected');
    socket.send(JSON.stringify({ type: 'run.cancel', run_id: runId }));
  }

  controlRun(runId: string, type: 'run.pause' | 'run.resume' | 'run.background' | 'run.foreground'): void {
    if (!this.live) {
      if (type === 'run.pause' || type === 'run.resume') this.mockControls.get(runId)?.(type === 'run.pause' ? 'run.paused' : 'run.resumed');
      return;
    }
    if (!this.hasEventProtocol()) throw new BackendError('这个后端版本不支持暂停/继续，请升级 Atlas 后端', 'This backend does not support Agent Run controls');
    const socket = this.runSockets.get(runId);
    if (socket?.readyState !== WebSocket.OPEN) throw new BackendError('和后端的连接已断开，这条操作没能送达', 'Agent Runtime socket is not connected');
    socket.send(JSON.stringify({ type, run_id: runId }));
  }
}
