export interface HealthResponse {
  status: 'ok' | string;
  version: string;
}

export interface ModelInfo {
  id: string;
  name?: string;
  provider?: string;
  litellm_model?: string;
  /** Longest reply the model may write; the backend default is 16384. */
  max_output_tokens?: number;
  /** Per million tokens, in the currency the user thinks in; enables cost estimates. */
  price?: { input?: number; output?: number; cached_input?: number };
  /** Merged models.dev + hand-filled capability fields (all optional). */
  capabilities?: ModelCapabilities;
  /** Reasoning efforts this model accepts, e.g. ["minimal","low","medium","high"]. */
  reasoning_efforts?: string[];
  /** Catalog provider id this model runs through; absent = legacy gateway behaviour. */
  atlas_provider?: string;
  /** Native model id without the LiteLLM prefix. */
  native_model?: string;
  base_url?: string | null;
  [key: string]: unknown;
}

export interface ModelCapabilities {
  context_window?: number;
  max_output_tokens?: number;
  supports_vision?: boolean;
  supports_tools?: boolean;
  supports_reasoning?: boolean;
  /** Provider-declared OpenAI-compatible service tiers; Atlas requests priority only when explicitly declared. */
  service_tiers?: string[];
}

export interface ModelListResponse {
  models: ModelInfo[];
  current: string;
}

export interface ConfigurationResponse extends ModelListResponse {
  gateway_base_url: string;
  api_key_configured: boolean;
  compression_model: string;
  subagents_enabled?: boolean;
  subagent_default_model?: string;
  subagent_max_concurrent?: number;
}

export interface CustomModelRequest {
  id: string;
  name: string;
  provider: string;
  litellm_model: string;
  /** Longest reply the model may write; the backend default is 16384. */
  max_output_tokens?: number;
  /** Per million tokens, in the currency the user thinks in; enables cost estimates. */
  price?: { input?: number; output?: number; cached_input?: number };
  /** Catalog provider id this model runs through; absent = legacy gateway behaviour. */
  atlas_provider?: string;
  /** Native model id without the LiteLLM prefix. */
  native_model?: string;
  /** Per-model base URL override; null = follow the provider config or catalog default. */
  base_url?: string | null;
  capabilities?: ModelCapabilities;
}

/** PATCH-style edit of an existing custom model (PUT /api/models/custom/{id}); keys are managed elsewhere. */
export interface CustomModelUpdateRequest {
  name?: string;
  base_url?: string | null;
  litellm_model?: string;
  native_model?: string | null;
  atlas_provider?: string | null;
  max_output_tokens?: number;
  price?: { input?: number; output?: number; cached_input?: number };
  capabilities?: ModelCapabilities;
}

/** One provider of the fixed catalog: what Atlas knows how to talk to. */
export interface ProviderCatalogEntry {
  id: string;
  /** Chinese display name, e.g. 深度求索. */
  label: string;
  atlas_provider: string;
  api_mode: 'openai' | 'anthropic_messages' | string;
  default_base_url: string;
  docs_url?: string | null;
  notes?: string | null;
}

/** One key slot of a provider: metadata only, the secret never leaves the backend keyring. */
export interface KeySlotInfo {
  id: string;
  label?: string;
  /** Epoch seconds the key stays in cooldown; absent/past = usable. */
  cooldown_until?: number | null;
  last_error?: string | null;
  request_count?: number;
}

/** GET /api/providers row: the catalog entry merged with this installation's state. */
export interface ProviderState extends ProviderCatalogEntry {
  /** True once at least one key is stored for this provider. */
  configured: boolean;
  /** Configured base URL override; null = use default_base_url. */
  base_url?: string | null;
  key_count: number;
  keys: KeySlotInfo[];
}

/** How much the model may think per run phase; disabled = the previous single-effort behaviour. */
export interface ReasoningStagesConfig {
  enabled: boolean;
  planning: ReasoningEffort;
  execution: ReasoningEffort;
  verification: ReasoningEffort;
}

export type UsageGroup = 'day' | 'conversation' | 'model';

export interface UsageTotals {
  runs: number;
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
  /** cached / input; null when nothing was sent. */
  cache_hit_rate: number | null;
  /** null when any record in the group has no known price. */
  est_cost: number | null;
}

export interface UsageRow extends UsageTotals {
  key: string;
  label: string;
  /** Why the prompt cache missed on the latest run in this group, as a ready-to-show Chinese sentence. */
  cache_miss_reason?: string;
}

export interface UsageReport { rows: UsageRow[]; totals: UsageTotals; models?: string[] }

export interface ConnectionTestResponse {
  ok: boolean;
  model: string;
  message: string;
}

/** POST /api/models/test: one tiny completion against a model's own provider endpoint. */
export interface ModelTestResponse {
  ok: boolean;
  latency_ms?: number;
  error?: string;
}

export interface ConversationSummary {
  id: string;
  title: string;
  updated_at?: string;
  pinned?: boolean;
  archived?: boolean;
  /** Working directory the conversation's last run used. */
  workspace?: string | null;
  /** Set once the conversation runs in its own git worktree. */
  worktree_path?: string | null;
  worktree_branch?: string | null;
  base_branch?: string | null;
  parent_conversation_id?: string | null;
  permission_mode?: PermissionMode | null;
  fork_message_id?: string | null;
  /** Extra absolute directories the Agent may touch besides the workspace. */
  allowed_paths?: string[] | null;
  /** `atlas` or an external Agent id (codex, claude…). */
  executor?: string | null;
  sandbox?: SandboxSettings | null;
  /** Further directories this conversation works in, besides `workspace` (at most 5). */
  extra_roots?: string[] | null;
  /** Where the conversation came from, e.g. `telegram` for tasks sent from the phone. */
  source?: string | null;
  [key: string]: unknown;
}

export interface ConversationUpdate {
  title?: string;
  pinned?: boolean;
  archived?: boolean;
  workspace?: string;
  permission_mode?: PermissionMode;
  allowed_paths?: string[];
  executor?: string;
  /** `null` turns the sandbox off. */
  sandbox?: SandboxSettings | null;
  extra_roots?: string[];
}

export interface RewindResult { rewind_id: string; removed_messages: number; restored_files: string[]; skipped: Array<{ path: string; reason: string }> }
export interface CustomTool {
  id: string; name: string; description: string; command: string[];
  input_schema: Record<string, unknown>; timeout_s: number; enabled: boolean;
}
export interface TelegramSettings {
  enabled: boolean; bot_token_set: boolean; allowed_user_ids: number[]; default_workspace: string;
  notify_on: Array<'completed' | 'failed' | 'approval'>;
}
export interface ProjectSource {
  id: string; kind: 'file' | 'folder' | 'url' | 'note'; title: string; path?: string | null; url?: string | null;
  text?: string | null; bytes: number; added_at: string;
}
export interface ProjectSources { instructions: string; sources: ProjectSource[] }

export type SandboxSettings =
  | { type: 'docker'; image?: string; network?: boolean }
  | { type: 'ssh-bwrap'; network?: boolean };
export interface ExternalAgentInfo { id: string; name: string; available: boolean; version: string | null; detail: string }
export interface SandboxStatus { docker: { available: boolean; version: string | null; detail: string } }
export interface WorkspaceVersion {
  id: string; run_id: string | null; conversation_id: string | null; created_at: string; bytes: number; source: 'checkpoint' | 'git';
}
export interface CheckItem { file?: string; line?: number; col?: number; severity: 'error' | 'warning' | 'info'; code?: string; message: string; test?: string }
export interface CheckResults {
  kind: string; tool: string; passed: number; failed: number; skipped: number; duration_ms?: number; items: CheckItem[];
}

export interface ConversationCreateRequest {
  title?: string;
  parent_conversation_id?: string;
}

export interface ConversationMessage {
  id: string;
  conversation_id: string;
  role: 'user' | 'assistant' | 'system' | string;
  content: string;
  created_at?: string;
  [key: string]: unknown;
}

export interface ToolInfo {
  name: string;
  description: string;
  server: string;
  input_schema: Record<string, unknown>;
}

export interface ToolListResponse {
  servers: string[];
  tool_count: number;
  tools: ToolInfo[];
}

export interface ComposerMention {
  kind: 'file' | 'conversation' | 'resource' | 'element' | 'quote';
  id: string;
  label: string;
  hint?: string;
}

export interface RunStartRequest {
  type: 'run.start';
  run_id: string;
  content: string;
  conversation_id: string;
  model?: string;
  attachments?: string[];
  active_skills?: string[];
  /** Raw composer text before @/quote context is serialized into `content`. */
  composer_text?: string;
  /** Composer mention chips; persisted with the user message so editing can restore them. */
  composer_mentions?: ComposerMention[];
  /** `plan` explores read-only and waits for run.plan.approve before acting. */
  mode?: 'act' | 'plan';
  /** Absolute working directory for local tools; remembered per conversation. */
  workspace?: string;
  /** Non-image files: text is inlined, anything else is stored and its path passed to the Agent. */
  files?: RunFile[];
  /** Run in the conversation's own git worktree, created from base_branch on first use. */
  worktree?: { base_branch?: string };
  profile_id?: string;
  /** One-run tool allow/deny override (e.g. custom command frontmatter metadata). */
  tool_allow?: string[];
  tool_deny?: string[];
  reasoning_effort?: ReasoningEffort;
  /** Workspace-relative files whose content is added to the message (@ mentions). */
  context_files?: string[];
  /** Other conversations summarised into the message (# mentions), at most three. */
  context_conversations?: string[];
  /** Side question: uses the conversation as context but is not saved to it; read-only tools. */
  ephemeral?: boolean;
  /** Create a fresh in-memory conversation instead of reading the persistent source session. */
  ephemeral_blank?: boolean;
  /** Snapshot copied into this transient turn so the source may be deleted without breaking follow-ups. */
  ephemeral_context?: string;
  /** FULL_ACCESS is the default; stricter modes ask before writes or refuse them. */
  permission_mode?: PermissionMode;
  allowed_paths?: string[];
  extra_roots?: string[];
  executor?: string;
  sandbox?: SandboxSettings | null;
}

export type PermissionMode = 'full_access' | 'ask_each' | 'ask_writes' | 'auto_file' | 'plan' | 'read_only';

/** One command inside a Claude-style hook group. */
export interface HookSpec { type?: string; command?: string; timeout?: number; [key: string]: unknown }
/** Atlas hooks carry a single `command`; Claude/plugin hooks carry a `matcher` and a list of specs. */
export interface HookConfig {
  id: string; event: string; command: string; timeout_s: number; enabled: boolean;
  /** `atlas` for hooks Atlas owns; Claude settings ones read `claude:user|project|local`, plugins `plugin`. */
  source?: string;
  /** Claude matcher pattern (tool name etc.); `null` means it matches everything. */
  matcher?: string | null;
  hooks?: HookSpec[];
}
/** One recent hook execution as returned by `GET /api/hooks` and the test endpoint. */
export interface HookLog {
  hook_id?: string;
  event: string;
  exit_code: number;
  duration_ms: number;
  output?: string;
  stderr?: string;
  source?: string;
}

/** A discovered plugin bundle (Claude Code format or Atlas native). */
export interface PluginInfo {
  name: string;
  display_name?: string;
  version: string;
  description?: string;
  author?: unknown;
  path?: string;
  /** `local`, `git`, `marketplace` or a built-in root name. */
  source?: string;
  marketplace?: string | null;
  skills?: string[];
  commands?: string[];
  agents?: string[];
  hooks?: number;
  mcp_servers?: string[];
  capability_groups?: PluginCapabilityGroup[];
  enabled: boolean;
  loaded: boolean;
  update_available?: boolean;
}
export interface PluginCapabilityItem {
  kind: string;
  name: string;
  description: string;
  source: string;
  source_type: string;
  loaded: boolean;
  execution: 'runtime' | 'metadata-only';
  requested_tools: string[];
  network_access: string;
  approval: string;
}
export interface PluginCapabilityGroup {
  kind: string;
  label: string;
  count: number;
  items: PluginCapabilityItem[];
}
/** `report` summarises what a reload of every plugin contributed. */
export interface PluginReloadReport { loaded: string[]; skipped: Array<{ name?: string; reason?: string }>; errors: Record<string, string> }
export interface PluginActionResult { name: string; path?: string; removed?: boolean; enabled?: boolean; report?: PluginReloadReport }
/** Fields of one published version that decide whether it can replace an installed bundle. */
export interface PluginVersionFacts {
  peerDependencies: Record<string, string>;
  /** A deprecation message, `true` for a bare flag, otherwise `false`. */
  deprecated: string | boolean;
  /** DSH metadata; an object `bundle` marks a DSH plugin bundle. */
  dsh: Record<string, unknown>;
}
/** The ordered registries an install or version read may ask, and why. */
export interface PluginRegistryPlan {
  /** Normalised registry URLs (credentials stripped); `null` is pnpm's own registry. */
  registries: Array<string | null>;
  requested: string | null;
  decision: string;
  registryRefusal: string | null;
  specKind: string | null;
  specHost: string | null;
  directSource: string;
  fallbackAllowed: boolean;
}
/** One registry attempt in order; failures carry the attribution that allowed or denied fallback. */
export interface PluginRegistryAttempt {
  registry: string | null;
  ok: boolean;
  failureKind: string | null;
  attribution: string | null;
}
/** `GET /api/plugins/registry/versions`: installed version, upgrades and gating facts. */
export interface PluginRegistryVersions {
  name: string;
  /** The registry that answered, normalised and without credentials. */
  registry: string;
  registryPlan: PluginRegistryPlan;
  registryAttempts: PluginRegistryAttempt[];
  installed: string;
  target_version: string;
  /** Published versions strictly newer than `installed`, ascending; prereleases included. */
  newer_versions: string[];
  facts: PluginVersionFacts;
}
/** A cancellable npm/git/local install operation as returned by the plugin install routes. */
export interface PluginInstallSnapshot {
  requestId: string;
  status: 'queued' | 'running' | 'awaiting_approval' | 'cancelling' | 'cancelled' | 'completed' | 'failed' | 'too_late' | 'unknown' | string;
  phase?: string;
  approvalRequired?: string[];
  registryPlan?: PluginRegistryPlan;
  registryAttempts?: PluginRegistryAttempt[];
  failureKind?: string;
  failureAttribution?: string;
  failureSummary?: string;
  [key: string]: unknown;
}
/** A registered plugin marketplace. */
export interface MarketplaceInfo { name?: string; type?: string; source?: string; path?: string; ref?: string | null; plugins?: number }
/** One entry of a marketplace.json catalog. */
export interface MarketplacePluginEntry { name?: string; description?: string; source?: string | { [key: string]: unknown }; marketplace?: string; [key: string]: unknown }

/** A user-defined command (Markdown command or exported Recipe) as returned by `GET /api/commands`. */
export interface CustomCommandInfo {
  id: string;
  name: string;
  description?: string | null;
  argument_hint?: string | null;
  source: string;
  source_priority?: number;
  /** Set when the command is backed by an Atlas Recipe; rendering then follows the recipe path. */
  recipe_id?: string | null;
}
/** Result of `POST /api/commands/render`. */
export interface CommandRenderResult {
  prompt: string;
  model?: string | null;
  tool_allow?: string[] | null;
  tool_deny?: string[] | null;
  mode?: 'act' | 'plan';
  [key: string]: unknown;
}

/** One scannable item found in an external agent's config. */
export interface ExternalImportItem {
  kind: string;
  name: string;
  path: string;
  action?: string;
  conflict?: boolean;
  detail?: string;
}
/** Result of `GET /api/import/external/scan`. */
export interface ExternalImportScan { source: string; items: ExternalImportItem[]; sources?: string[] }
/** Result of `POST /api/import/external`. */
export interface ExternalImportResult { imported: number; skipped: number; report?: unknown }

export interface PullRequestInfo {
  number: number; title: string; url: string; state: string; draft: boolean; base: string; head: string;
  checks: Array<{ name: string; status: string; conclusion: string | null; url?: string | null }>;
}

export type ReasoningEffort = 'off' | 'minimal' | 'low' | 'medium' | 'high';

export interface AgentProfile {
  id: string;
  name: string;
  description?: string;
  instructions?: string;
  model?: string | null;
  reasoning_effort?: ReasoningEffort | null;
  active_skills?: string[];
  tools?: { allow: string[] | null; deny: string[] };
  mode?: 'act' | 'plan';
}

export interface Recipe {
  id: string;
  name: string;
  description?: string;
  prompt: string;
  params: Array<{ name: string; label?: string; default?: string }>;
  active_skills?: string[];
  mode?: 'act' | 'plan';
  workspace?: string | null;
  profile_id?: string | null;
}

export interface WorktreeInfo {
  path: string;
  branch: string;
  base_branch: string;
  ahead: number;
  behind: number;
  dirty: boolean;
  changed_files: string[] | number;
}

export interface RunFile {
  name: string;
  mime: string;
  data_base64: string;
}

export interface RunChangeFile {
  path: string;
  workspace: string;
  status: 'added' | 'modified' | 'deleted';
  additions: number;
  deletions: number;
  diff: string;
  truncated?: boolean;
}

export interface WorkspaceEntry {
  name: string;
  path: string;
  type: 'file' | 'dir';
  size?: number | null;
  git?: string | null;
}

export interface WorkspaceTreemapResult {
  root: string;
  files: Array<{ path: string; size: number }>;
  file_count: number;
  total_bytes: number;
  truncated: boolean;
  max_files: number;
}

export interface WorkspaceFile {
  path: string;
  content: string;
  truncated: boolean;
  binary: boolean;
  sha256?: string;
}

export interface ProcessInfo {
  id: string;
  command: string;
  cwd?: string;
  status: 'running' | 'exited' | string;
  exit_code?: number | null;
  started_at?: string;
  run_id?: string | null;
}

export interface SkillInfo {
  name: string;
  description: string;
  category: string;
  tags: string[];
}

export interface AgentCapabilityInfo {
  name: string;
  description: string;
  source: string;
}

export interface RuntimeEventEnvelope {
  type: 'agent_event';
  event_id: string;
  run_id: string;
  sequence: number;
  timestamp: string;
  event: string;
  data?: Record<string, unknown>;
}

export interface ApprovalResponse {
  type: 'approval.response';
  event_id: string;
  choice: 'allow' | 'allow_once' | 'allow_always' | 'deny';
  reason?: string;
}

export interface ResumeRequest {
  type: 'resume';
  run_id: string;
  after_sequence: number;
}

export type RuntimeStreamEvent = RuntimeEventEnvelope;

export interface KnowledgeEntry {
  id: string;
  content: string;
  source: string;
  category: string;
  metadata?: Record<string, unknown>;
  created_at?: string;
  [key: string]: unknown;
}

export interface MCPServerInfo {
  name: string;
  tool_count: number;
  tools: string[];
}

export interface MCPServerListResponse {
  servers: MCPServerInfo[];
}

export interface MCPServerAddRequest {
  name: string;
  transport: 'stdio' | 'sse';
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  url?: string;
}

// -- C6: /init 提案、LSP 诊断与服务状态 -------------------------------------

/** POST /api/init/preview 里对工作区的只读扫描结果。 */
export interface InitScan {
  /** 探到的语言与大致文件数（最多 10 项）。 */
  languages: Array<{ name: string; count: number }>;
  package_managers: string[];
  build_commands: string[];
  test_commands: string[];
  lint_commands: string[];
  typecheck_commands: string[];
  entrypoints: string[];
  /** AGENTS.md / CLAUDE.md / .atlas/rules.md 等规则文件是否已经存在。 */
  existing: Record<string, boolean>;
}

/** AGENTS.md 提案：现有内容、提议内容和两者的 unified diff（为空表示无需改动）。 */
export interface InitProposal {
  path: string;
  exists: boolean;
  existing_content: string;
  proposed_content: string;
  scan: InitScan;
  diff: string;
}

export interface InitApplyResult { written: boolean }

/** 一条 LSP 诊断；severity ∈ error|warning|information|hint。 */
export interface LspDiagnostic {
  line: number;
  column: number;
  severity: 'error' | 'warning' | 'information' | 'hint';
  code?: string;
  message: string;
}

/** GET /api/runs/{run_id}/diagnostics 的一个文件条目（fresh 快照，不是增量）。 */
export interface RunDiagnosticsFile { path: string; count: number; diagnostics: LspDiagnostic[] }
export interface RunDiagnostics { files: RunDiagnosticsFile[] }

/** GET /api/lsp/status 的一个服务条目：本机是否装了某个语言服务。 */
export interface LspServerStatus { id: string; languages: string[]; available: boolean; hint?: string | null }
export interface LspStatus { servers: LspServerStatus[] }

/**
 * One row of `GET /api/task-index/tasks` (the independent task index).
 * The index is a derived store: `workspace_identity` is the readable workspace
 * path/URI and `snippet` is a bounded excerpt of the indexed title+preview.
 */
export interface TaskIndexTask {
  task_id: string;
  title: string;
  workspace_key?: string;
  workspace_identity?: string;
  created_at?: string;
  updated_at?: string;
  pinned?: boolean;
  archived?: boolean;
  unread?: boolean;
  message_count?: number;
  preview?: string;
  searchable_text?: string;
  /** Present when `snippet=1` was requested (or always on search). */
  snippet?: string | null;
  provider?: string;
  mode?: string;
  model?: string;
  migration_source?: string;
  forked_from_task_id?: string;
  task_status?: string;
  root_path?: string;
  worktree_root?: string;
  cron_automation_id?: string;
  off_peak_task_id?: string;
  remote_session_id?: string;
  generation?: number;
  scope_key?: string;
  [key: string]: unknown;
}

/** One page of the task index, including the unpaged match total. */
export interface TaskIndexPage {
  items: TaskIndexTask[];
  next_cursor: string | null;
  total: number;
  has_more: boolean;
  sort_by: 'updated' | 'created';
  kind: 'all' | 'pinned' | 'archived';
  workspace_key?: string | null;
}

/** One task group stored in the same database as the index. */
export interface TaskIndexGroup {
  group_id: string;
  name: string;
  workspace_key: string;
  position: number;
  created_at?: string;
  updated_at?: string;
  members: string[];
  member_count: number;
}

export interface TaskIndexGroupList { items: TaskIndexGroup[]; workspace_key?: string | null }

/** List-view query surface of the task index. */
export interface TaskIndexQuery {
  q?: string;
  sortBy?: 'updated' | 'created';
  kind?: 'all' | 'pinned' | 'archived';
  snippet?: boolean;
  limit?: number;
  cursor?: string;
  workspace?: string;
  archived?: boolean;
  pinned?: boolean;
}
