import { localizeTable, t } from '../services/i18n';
import { create } from 'zustand';
import { todoEditMessage, type TodoItem } from '../components/runInsights';
import { BackendAdapter, BackendError } from '@atlas/backend-adapter';
import type { BackendStartupProgress } from '../../shared/ipc';
import type { AgentCapabilityInfo, AgentProfile, CustomCommandInfo, CustomModelUpdateRequest, InitProposal, PermissionMode, ConfigurationResponse, ConversationMessage, ConversationSummary, ConversationUpdate, CustomModelRequest, ModelListResponse, ProviderState, ReasoningEffort, ReasoningStagesConfig, Recipe, RewindResult, RunFile, RuntimeEventEnvelope, SkillInfo, ToolListResponse } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRun, AgentRunStatus } from '../../types/runtime';
import type { Artifact } from '../../types/artifact';
import { applyRuntimeEvent, isRuntimeEvent, MAX_RUN_EVENTS, normalizeRuntimeEvent, trimRunEvents } from '../services/runtimeEvents';
import { createEventBuffer } from '../services/eventBuffer';
import { api } from '../services/api';
import { recordPendingCommand, settlePendingCommand } from '../services/pendingCommandLedger';
import { notificationIsSilent, shouldNotify, type NotificationKind } from '../services/notificationsSettings';
import { createPersistentSlice, type PersistentSlice } from './persistentSlice';
import { conversationProjectionStore, projectionEpochForRunId, projectionRunFromAgentRun } from './conversationProjection';
type SetPersistent = (partial: Partial<PersistentSlice> | ((state: PersistentSlice) => Partial<PersistentSlice>)) => void;

const desktopApiBaseUrl = typeof window === 'undefined' ? undefined : window.atlasDesktop?.apiBaseUrl;

/** Extra context picked in the composer: @files from the workspace, #conversations, and quoted messages. */
export interface ContextRefs { files: string[]; conversations: string[]; quotes?: string[] }
/** One mention chip as persisted with a user message; mirrors Composer's MentionItem. */
export interface ComposerMentionRef { kind: 'file' | 'conversation' | 'resource' | 'element' | 'quote'; id: string; label: string; hint?: string }
/** Raw composer state (before @/quote text serialization) kept for historical edits. */
export interface ComposerContextInput { text: string; mentions: ComposerMentionRef[] }
/** One image/video the user sent, retained for the live user row (small inline copy or `atlas-attachment://` ref). */
export interface PromptMedia { kind: 'image' | 'video'; url: string; name?: string; mime?: string }
/** What the user sends: text, images (data URLs), other files, and referenced context. */
export interface Outgoing { content: string; attachments: string[]; files: RunFile[]; /** Bounded media echo of this message; unlike `attachments`, survives slimPrompt. */ media?: PromptMedia[]; refs?: ContextRefs; /** Raw composer text/mentions, persisted for later edits. */ composerText?: string; composerMentions?: ComposerMentionRef[]; /** Explicit $skill references for this message only. */ messageSkills?: string[]; /** One-off role for this message only. */ profileId?: string; /** Persistent agent that owns this run (run.start carries agent_id). */ agentId?: string }
export interface QueuedMessage extends Outgoing {
  id: string;
  /** Run settings frozen when this item was queued. */
  model?: string;
  reasoningEffort?: ReasoningEffort | '';
  permissionMode?: PermissionMode;
  runMode?: 'act' | 'plan';
  dispatched?: boolean;
}
/** How a message typed while a run is working is delivered: folded into the run now, or run afterwards. */
export type FollowUpMode = 'steer' | 'redirect' | 'queue';
/** Command-parsed metadata (model, tool allow/deny) that applies to exactly one run, then is discarded. */
export interface PendingRunOverrides { model?: string; tool_allow?: string[]; tool_deny?: string[] }
/** 一次「在 Atlas 内打开工作区文件」的请求；nonce 递增，同一文件也能重复触发。 */
export interface FileOpenRequest { file: string; line: number | null; column: number | null; nonce: number }
/** Model context a plugin UI page asked the host to include in the active conversation. */
export interface PluginUiContext { text: string; plugin?: string; surface?: string; receivedAt: number }

export const backend = new BackendAdapter({ baseUrl: desktopApiBaseUrl || import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8765' });

interface AtlasState extends PersistentSlice {
  apiBaseUrl: string;
  providerBaseUrl: string;
  apiKeyConfigured: boolean;
  compressionModel: string;
  subagentsEnabled: boolean;
  subagentDefaultModel: string;
  subagentMaxConcurrent: number;
  /** The backend's model configuration has been read at least once (apiKeyConfigured is meaningful). */
  configLoaded: boolean;
  settingsBusy: boolean;
  connectionTest: { ok: boolean; message: string } | null;
  mode: 'mock' | 'backend';
  connected: boolean;
  /** H8 §10.4: 桌面后端还在启动（主进程 backend:startup-progress 事件驱动）；相关入口显示「启动中」。 */
  backendStarting: boolean;
  /** 最近一次启动进度详情（如仍在启动的组件名），可能为 null。 */
  startupDetail: string | null;
  busy: boolean;
  paused: boolean;
  error: string | null;
  /** 原始报错（多为英文），错误横幅的「详细信息」里展开；没有原始报错时为 null。 */
  errorDetail: string | null;
  model: string;
  conversationModels: Record<string, string>;
  models: ModelListResponse['models'];
  /** Supported model services (catalog + this installation's keys and endpoints). */
  providers: ProviderState[];
  /** Per-phase thinking budget; disabled = the previous single-effort behaviour. */
  reasoningStages: ReasoningStagesConfig;
  tools: ToolListResponse['tools'];
  skills: SkillInfo[];
  activeSkills: string[];
  capabilities: AgentCapabilityInfo[];
  conversations: ConversationSummary[];
  conversationsLoading: boolean;
  loadingMessagesConversationId: string | null;
  creatingConversation: boolean;
  /** Workspace kept on the local-only blank conversation draft until its first message. */
  draftWorkspace: string | null;
  /** Project that owns the current blank draft; keeps same-directory projects separate. */
  draftProjectId: string | null;
  conversationMessages: Record<string, ConversationMessage[]>;
  /** 每个会话是否还有更早的历史消息（拉到没有更早的一页后变 false）。 */
  messagesHasEarlier: Record<string, boolean>;
  /** 正在向上翻页（加载更早消息）的会话。 */
  loadingEarlierConversationId: string | null;
  activeConversationId: string;
  runs: AgentRun[];
  activeRunId: string | null;
  artifacts: Artifact[];
  addArtifact: (artifact: Artifact) => void;
  /** Follow-up messages waiting for their conversation's run to end; sent in order. */
  queue: Record<string, QueuedMessage[]>;
  /** A stopped run pauses its conversation's queue instead of starting the next message. */
  queuePaused: Record<string, boolean>;
  queuePauseReason: Record<string, 'manual' | 'error' | 'stopped' | undefined>;
  queueEditLocks: Record<string, string>;
  queueEditDrafts: Record<string, QueuedMessage>;
  /** Steers sent to a run and not yet confirmed by run.steered; they fall back to the queue if the run ends first. */
  pendingSteers: Record<string, QueuedMessage[]>;
  followUpMode: FollowUpMode;
  /** Mode for the next message: `plan` explores read-only and waits for approval. Resets after sending. */
  nextRunMode: 'act' | 'plan';
  /** Metadata a custom command parsed (model, tool allow/deny); consumed by the next run, then cleared. */
  pendingRunOverrides: PendingRunOverrides | null;
  /** Answers given to Agent questions, by input event id. */
  answers: Record<string, string>;
  unread: string[];
  /** Per-conversation child task IDs with unread activity; one ID counts once. */
  subtaskUnread: Record<string, string[]>;
  pinned: string[];
  archived: string[];
  runPrompts: Record<string, Outgoing>;
  profiles: AgentProfile[];
  recipes: Recipe[];
  /** User-defined slash commands (Markdown commands and exported recipes) for the current workspace. */
  customCommands: CustomCommandInfo[];
  /** Role for new runs; the backend applies its model, skills, tools and mode. */
  profileId: string;
  reasoningEffort: ReasoningEffort | '';
  /** Conversations whose next run should start in their own git worktree. */
  worktreeRequests: Record<string, { base_branch?: string }>;
  /** /init：AGENTS.md 提案与对话框状态。open 时 App 挂着的 InitDialog 会显示。 */
  initOpen: boolean;
  initBusy: boolean;
  initApplying: boolean;
  initError: string | null;
  initProposal: InitProposal | null;
  initialize: () => Promise<void>;
  /** H8 §10.3: consume backend startup progress broadcast by the Electron main process. */
  applyStartupProgress: (progress: BackendStartupProgress) => void;
  openConversation: (conversation: ConversationSummary) => Promise<void>;
  /** 向上翻页：把当前已载入最早一条之前的一页历史拼到前面（滚动到顶部时调用）。 */
  loadEarlier: (conversationId: string) => Promise<void>;
  createConversation: (title?: string) => Promise<void>;
  startProposedConversation: (title: string, prompt: string, parentConversationId: string) => Promise<string | null>;
  beginConversationDraft: (workspace?: string | null, projectId?: string | null) => void;
  setDraftWorkspace: (workspace: string | null) => void;
  selectModel: (model: string) => Promise<void>;
  applySkill: (name: string) => void;
  removeSkill: (name: string) => void;
  refreshSkills: () => Promise<void>;
  saveProviderSettings: (baseUrl: string, apiKey: string) => Promise<boolean>;
  saveSubagentSettings: (enabled: boolean, defaultModel: string, maxConcurrent?: number) => Promise<boolean>;
  saveCompressionModel: (model: string) => Promise<boolean>;
  addCustomModel: (model: CustomModelRequest) => Promise<boolean>;
  /** C5: provider catalog, provider keys, custom-model edit/delete and reasoning stages. */
  loadProviders: () => Promise<void>;
  saveProviderConfig: (providerId: string, baseUrl: string | null) => Promise<boolean>;
  addProviderKey: (providerId: string, secret: string, label: string) => Promise<boolean>;
  removeProviderKey: (providerId: string, keyId: string) => Promise<void>;
  updateCustomModel: (modelId: string, patch: CustomModelUpdateRequest) => Promise<boolean>;
  deleteCustomModel: (modelId: string) => Promise<boolean>;
  saveReasoningStages: (config: ReasoningStagesConfig) => Promise<void>;
  testModelConnection: (model?: string) => Promise<void>;
  sendMessage: (content: string, attachments?: string[], files?: RunFile[], refs?: ContextRefs, profileId?: string, agentId?: string, messageSkills?: string[], composer?: ComposerContextInput) => Promise<void>;
  createRun: (conversationId: string, title: string) => AgentRun;
  appendEvent: (event: AgentEvent) => void;
  getRun: (runId: string) => AgentRun | undefined;
  setActiveRun: (runId: string | null) => void;
  setRunBackground: (runId: string, background: boolean) => void;
  removeRun: (runId: string) => void;
  approve: (eventId: string) => void;
  reject: (eventId: string) => void;
  respondToApproval: (eventId: string, choice: 'allow_once' | 'allow_always' | 'deny', reason?: string) => void;
  answerInput: (runId: string, eventId: string, text: string) => void;
  approvePlan: (runId: string, eventId: string, edits?: string) => void;
  trustRules: (runId: string, eventId: string, trust: boolean) => void;
  /** Per-conversation permission mode for the next runs; the backend remembers the last one used. */
  setPermissionMode: (conversationId: string, mode: PermissionMode) => void;
  /** Workspace, permission, executor, sandbox, extra directories: applied now and saved on the conversation. */
  setConversationSettings: (conversationId: string, patch: Omit<ConversationUpdate, 'title' | 'pinned' | 'archived'>) => void;
  togglePaused: () => void;
  stopTask: () => void;
  stopRun: (runId: string) => void;
  dismissError: () => void;
  setFollowUpMode: (mode: FollowUpMode) => void;
  setNextRunMode: (mode: 'act' | 'plan') => void;
  /** One-run overrides from custom command metadata; the next startRun consumes and clears them. */
  setPendingRunOverrides: (overrides: PendingRunOverrides | null) => void;
  removeQueued: (conversationId: string, id: string) => void;
  takeQueued: (conversationId: string, id: string) => QueuedMessage | undefined;
  moveQueued: (conversationId: string, id: string, beforeId: string | null) => void;
  restoreQueued: (conversationId: string, item: QueuedMessage, index: number) => void;
  editQueuedSettings: (conversationId: string, model?: string, permissionMode?: PermissionMode, runMode?: 'act' | 'plan') => void;
  lockQueueEdit: (conversationId: string, itemId: string | null) => void;
  cancelQueueEdit: (conversationId: string) => void;
  sendQueuedNow: (conversationId: string, id: string) => Promise<void>;
  sendNow: (content: string, attachments?: string[], files?: RunFile[], refs?: ContextRefs, composer?: ComposerContextInput) => Promise<void>;
  steerQueued: (conversationId: string, id: string) => void;
  /** Hands a user-edited todo list to the Agent: steered into the running task, or sent as a new message once it ended. */
  submitTodos: (conversationId: string, todos: TodoItem[]) => boolean;
  resumeQueue: (conversationId: string) => void;
  pauseQueue: (conversationId: string) => void;
  retryRun: (runId: string) => void;
  renameConversation: (id: string, title: string) => Promise<void>;
  deleteConversation: (id: string) => Promise<void>;
  removeDeletedConversations: (ids: string[]) => void;
  togglePinned: (id: string) => void;
  toggleArchived: (id: string) => Promise<boolean>;
  setConversationUnread: (id: string, unread: boolean) => void;
  exportConversation: (id: string, format?: 'json' | 'jsonl' | 'html' | 'md', open?: boolean) => Promise<void>;
  setWorkspace: (conversationId: string, workspace: string | null) => void;
  editMessage: (messageId: string, content: string, attachments?: string[], files?: RunFile[], refs?: ContextRefs, composer?: ComposerContextInput, options?: { rewindFiles?: boolean }) => Promise<RewindResult | null>;
  /** Drop a message and everything after it; with `files`, also undo what those runs changed. Returns the rewind to redo. */
  rewindTo: (messageId: string, files: boolean) => Promise<RewindResult | null>;
  redoRewind: (conversationId: string, rewindId: string) => Promise<boolean>;
  forkFrom: (messageId: string, summarize?: boolean) => Promise<void>;
  compactConversation: (id: string, note?: string) => Promise<string | null>;
  setProfile: (id: string) => void;
  reloadProfiles: () => Promise<void>;
  setReasoningEffort: (effort: ReasoningEffort | '') => void;
  requestWorktree: (conversationId: string, baseBranch: string | null) => void;
  refreshConversations: () => Promise<void>;
  duplicateConversation: (id: string) => Promise<void>;
  cancelSubtask: (runId: string, subtaskId: string) => void;
  steerSubtask: (runId: string, subtaskId: string, eventId: string, text: string) => boolean;
  saveRecipe: (runId: string, name: string) => Promise<boolean>;
  deleteRecipe: (id: string) => Promise<void>;
  runRecipe: (id: string, params: Record<string, string>) => Promise<void>;
  reloadCommands: (workspace?: string) => Promise<void>;
  /** /init：扫描当前工作区并生成 AGENTS.md 提案；没有工作目录时记录错误。 */
  runInit: () => Promise<void>;
  /** /init：写入提案内容。写入成功后关掉对话框并返回 true。 */
  applyInit: () => Promise<boolean>;
  closeInit: () => void;
  /** C6R: 内部「打开工作区文件」请求;FilesPanel 订阅消费并定位行(/review 打开文件等)。 */
  fileOpenRequest: FileOpenRequest | null;
  requestFileOpen: (file: string, line?: number | null, column?: number | null) => void;
  /** 插件页面通过受控桥接请求加入的模型上下文；由 installMcpAppBridge 写入。 */
  pendingPluginContext: PluginUiContext | null;
}

const terminal = new Set<AgentRunStatus>(['completed', 'failed', 'cancelled']);
const modelSelectionGeneration = new Map<string, number>();
const modelSelectionTail = new Map<string, Promise<unknown>>();
const queueDispatching = new Set<string>();

// -- 有界内存：run / artifact / answer / prompt 的保留上限 --
/** 常驻的运行记录上限；活跃运行与当前选中的运行永不淘汰。 */
export const MAX_RETAINED_RUNS = 40;
/** 产物列表上限；超出后淘汰最旧的产物。 */
export const MAX_RETAINED_ARTIFACTS = 500;
/** 已回答问题（input/approval/plan）的保留上限，防止长会话里答案表无限增长。 */
export const MAX_RETAINED_ANSWERS = 1_000;
/** 可重试提示词的保留上限。 */
export const MAX_RETAINED_RUN_PROMPTS = 60;
/** 运行中的用户行最多回显 4 个媒体（与 Composer 单条消息的图片上限一致）。 */
export const MAX_PROMPT_MEDIA_ITEMS = 4;
/** 超过这个长度的 data URL 不再内联保留，改写为内容寻址的 `atlas-attachment://` 引用。 */
export const MAX_PROMPT_INLINE_MEDIA_CHARS = 64 * 1024;
/** 每条提示词内联保留的 data URL 总字符上限；引用不计入。 */
export const MAX_PROMPT_INLINE_MEDIA_TOTAL_CHARS = 128 * 1024;
/** 文件附件转 data URL 后再计算摘要的 Base64 上限，避免为超大视频占用主线程。 */
const MAX_PROMPT_MEDIA_FILE_BASE64_CHARS = 8 * 1024 * 1024;

/** 终端运行的 LRU 淘汰：活跃运行与当前运行始终保留，多余的最旧运行被移除。 */
function pruneRuns(runs: AgentRun[], activeRunId: string | null): AgentRun[] {
  if (runs.length <= MAX_RETAINED_RUNS) return runs;
  const protectedIds = new Set<string>();
  for (const run of runs) if (!terminal.has(run.status)) protectedIds.add(run.id);
  if (activeRunId) protectedIds.add(activeRunId);
  const excess = runs.length - MAX_RETAINED_RUNS;
  const removable = runs.filter((run) => !protectedIds.has(run.id)).slice(0, excess);
  if (removable.length === 0) return runs;
  const dropped = new Set(removable.map((run) => run.id));
  return runs.filter((run) => !dropped.has(run.id));
}

function pruneArtifacts(artifacts: Artifact[]): Artifact[] {
  return artifacts.length > MAX_RETAINED_ARTIFACTS ? artifacts.slice(artifacts.length - MAX_RETAINED_ARTIFACTS) : artifacts;
}

/** 答案表按写入顺序保留最近 N 条；被淘汰的通常是早已离开视线的历史审批。 */
function capAnswers(answers: Record<string, string>): Record<string, string> {
  const keys = Object.keys(answers);
  if (keys.length <= MAX_RETAINED_ANSWERS) return answers;
  const next = { ...answers };
  for (const key of keys.slice(0, keys.length - MAX_RETAINED_ANSWERS)) delete next[key];
  return next;
}

const DATA_URL_MIME = /^data:([^;,]+)/i;
const MEDIA_EXTENSION = /\.(?:png|jpe?g|gif|webp|avif|bmp|svg|mp4|webm|mov|m4v|ogv)(?:$|[?#])/i;
const VIDEO_EXTENSION = /\.(?:mp4|webm|mov|m4v|ogv)(?:$|[?#])/i;

function promptMediaKind(mime: string, hint: string): PromptMedia['kind'] | null {
  const type = mime.trim().toLowerCase();
  if (type.startsWith('video/')) return 'video';
  if (type.startsWith('image/')) return 'image';
  if (VIDEO_EXTENSION.test(hint)) return 'video';
  if (MEDIA_EXTENSION.test(hint)) return 'image';
  // `atlas-attachment://` refs are only written for downscaled images; blob URLs come from the image picker.
  if (hint.startsWith('atlas-attachment://') || hint.startsWith('blob:')) return 'image';
  return null;
}

function base64Bytes(encoded: string): Uint8Array | null {
  try {
    const binary = atob(encoded);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
    return bytes;
  } catch {
    return null;
  }
}

/** SHA-256 of the decoded payload, as the same `atlas-attachment://` ref the Host persists. */
async function contentAddressedMediaRef(dataUrl: string): Promise<string | null> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return null;
  const comma = dataUrl.indexOf(',');
  if (comma < 0 || !/;base64/i.test(dataUrl.slice(0, comma))) return null;
  const bytes = base64Bytes(dataUrl.slice(comma + 1));
  if (!bytes) return null;
  try {
    // Copy into a plain ArrayBuffer so the digest accepts it regardless of the decoded buffer type.
    const copy = new Uint8Array(new ArrayBuffer(bytes.byteLength));
    copy.set(bytes);
    const digest = await subtle.digest('SHA-256', copy.buffer as ArrayBuffer);
    const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
    return `atlas-attachment://${hex}`;
  } catch {
    return null;
  }
}

/** A media file already staged in IndexedDB can be referenced without re-reading its bytes. */
function stagedMediaRef(file: RunFile): string | null {
  const stagingId = (file as RunFile & { stagingId?: unknown }).stagingId;
  if (typeof stagingId !== 'string') return null;
  const match = /^sha256:([0-9a-f]{64})$/i.exec(stagingId);
  return match ? `atlas-attachment://${match[1].toLowerCase()}` : null;
}

/** Add one media entry under the item and dedupe caps. */
function pushPromptMedia(target: PromptMedia[], seen: Set<string>, entry: PromptMedia): void {
  if (target.length >= MAX_PROMPT_MEDIA_ITEMS) return;
  const key = `${entry.kind}\0${entry.url}`;
  if (!entry.url || seen.has(key)) return;
  seen.add(key);
  target.push(entry);
}

/**
 * Synchronous subset of {@link buildPromptMedia}: refs and small data URLs only.
 * startRun uses it so the live row appears in the same tick; large inline
 * payloads are upgraded to refs asynchronously once their digest is ready.
 */
export function initialPromptMedia(attachments: string[], files: RunFile[] = [], previous?: PromptMedia[]): PromptMedia[] {
  const media: PromptMedia[] = [];
  const seen = new Set<string>();
  for (const raw of attachments) {
    if (media.length >= MAX_PROMPT_MEDIA_ITEMS) break;
    if (typeof raw !== 'string' || !raw.trim()) continue;
    const url = raw.trim();
    const mime = DATA_URL_MIME.exec(url)?.[1]?.trim().toLowerCase() ?? '';
    const kind = promptMediaKind(mime, url);
    if (!kind) continue;
    if (url.startsWith('data:')) {
      if (url.length <= MAX_PROMPT_INLINE_MEDIA_CHARS) pushPromptMedia(media, seen, { kind, url, ...(mime ? { mime } : {}) });
    } else if (url.startsWith('atlas-attachment://') || url.startsWith('blob:')) {
      pushPromptMedia(media, seen, { kind, url, ...(mime ? { mime } : {}) });
    }
  }
  for (const file of files) {
    if (media.length >= MAX_PROMPT_MEDIA_ITEMS) break;
    const mime = typeof file.mime === 'string' ? file.mime : '';
    const kind = promptMediaKind(mime, typeof file.name === 'string' ? file.name : '');
    if (!kind) continue;
    const name = typeof file.name === 'string' ? file.name : undefined;
    const staged = stagedMediaRef(file);
    if (staged) {
      pushPromptMedia(media, seen, { kind, url: staged, ...(name ? { name } : {}), ...(mime ? { mime } : {}) });
      continue;
    }
    if (typeof file.data_base64 !== 'string' || !file.data_base64) continue;
    const url = `data:${mime || 'application/octet-stream'};base64,${file.data_base64}`;
    if (url.length <= MAX_PROMPT_INLINE_MEDIA_CHARS) {
      pushPromptMedia(media, seen, { kind, url, ...(name ? { name } : {}), ...(mime ? { mime } : {}) });
    }
  }
  // Retried runs only keep refs (their payloads were already released); reuse them for the new live row.
  if (!media.length && previous?.length) return clampPromptMedia(previous);
  return clampPromptMedia(media);
}

/**
 * Full media echo kept with a live prompt: small inline copies plus content-addressed
 * references. Large payloads become `atlas-attachment://<sha256>` (the same digest the
 * renderer staged), so runPrompts never pins multi-megabyte Base64.
 */
export async function buildPromptMedia(attachments: string[], files: RunFile[] = [], previous?: PromptMedia[]): Promise<PromptMedia[]> {
  const media: PromptMedia[] = [];
  const seen = new Set<string>();
  for (const raw of attachments) {
    if (media.length >= MAX_PROMPT_MEDIA_ITEMS) break;
    if (typeof raw !== 'string' || !raw.trim()) continue;
    const url = raw.trim();
    const mime = DATA_URL_MIME.exec(url)?.[1]?.trim().toLowerCase() ?? '';
    const kind = promptMediaKind(mime, url);
    if (!kind) continue;
    if (url.startsWith('data:')) {
      if (url.length <= MAX_PROMPT_INLINE_MEDIA_CHARS) {
        pushPromptMedia(media, seen, { kind, url, ...(mime ? { mime } : {}) });
      } else {
        const ref = await contentAddressedMediaRef(url);
        if (ref) pushPromptMedia(media, seen, { kind, url: ref, ...(mime ? { mime } : {}) });
      }
    } else if (url.startsWith('atlas-attachment://') || url.startsWith('blob:')) {
      pushPromptMedia(media, seen, { kind, url, ...(mime ? { mime } : {}) });
    }
  }
  for (const file of files) {
    if (media.length >= MAX_PROMPT_MEDIA_ITEMS) break;
    const mime = typeof file.mime === 'string' ? file.mime : '';
    const kind = promptMediaKind(mime, typeof file.name === 'string' ? file.name : '');
    if (!kind) continue;
    const name = typeof file.name === 'string' ? file.name : undefined;
    const staged = stagedMediaRef(file);
    if (staged) {
      pushPromptMedia(media, seen, { kind, url: staged, ...(name ? { name } : {}), ...(mime ? { mime } : {}) });
      continue;
    }
    if (typeof file.data_base64 !== 'string' || !file.data_base64 || file.data_base64.length > MAX_PROMPT_MEDIA_FILE_BASE64_CHARS) continue;
    const url = `data:${mime || 'application/octet-stream'};base64,${file.data_base64}`;
    if (url.length <= MAX_PROMPT_INLINE_MEDIA_CHARS) {
      pushPromptMedia(media, seen, { kind, url, ...(name ? { name } : {}), ...(mime ? { mime } : {}) });
    } else {
      const ref = await contentAddressedMediaRef(url);
      if (ref) pushPromptMedia(media, seen, { kind, url: ref, ...(name ? { name } : {}), ...(mime ? { mime } : {}) });
    }
  }
  if (!media.length && previous?.length) return clampPromptMedia(previous);
  return clampPromptMedia(media);
}

function samePromptMedia(left: readonly PromptMedia[] | undefined, right: readonly PromptMedia[] | undefined): boolean {
  if (left === right) return true;
  if (!left || !right || left.length !== right.length) return false;
  return left.every((entry, index) => entry.kind === right[index].kind && entry.url === right[index].url
    && entry.name === right[index].name && entry.mime === right[index].mime);
}

/** Enforce the media budget on anything kept in runPrompts: refs always, inline data URLs only within limits. */
export function clampPromptMedia(media: readonly PromptMedia[] | undefined): PromptMedia[] {
  if (!media?.length) return [];
  const kept: PromptMedia[] = [];
  const seen = new Set<string>();
  let inlineChars = 0;
  for (const entry of media) {
    if (kept.length >= MAX_PROMPT_MEDIA_ITEMS) break;
    if (!entry || (entry.kind !== 'image' && entry.kind !== 'video') || typeof entry.url !== 'string') continue;
    const url = entry.url.trim();
    if (!url || !/^(?:data:|atlas-attachment:\/\/[0-9a-f]{64}$|blob:)/i.test(url)) continue;
    const key = `${entry.kind}\0${url}`;
    if (seen.has(key)) continue;
    if (url.startsWith('data:')) {
      if (url.length > MAX_PROMPT_INLINE_MEDIA_CHARS || inlineChars + url.length > MAX_PROMPT_INLINE_MEDIA_TOTAL_CHARS) continue;
      inlineChars += url.length;
    }
    seen.add(key);
    kept.push({
      kind: entry.kind,
      url,
      ...(typeof entry.name === 'string' && entry.name ? { name: entry.name } : {}),
      ...(typeof entry.mime === 'string' && entry.mime ? { mime: entry.mime } : {}),
    });
  }
  return kept;
}

/**
 * 提示词只保留可重试的元信息：Base64 原图/附件在运行开始后立即释放；
 * 媒体回显走 `media`（小图内联 + 引用），所以 live 用户行仍能看到已发送内容。
 */
export function slimPrompt(prompt: Outgoing): Outgoing {
  return {
    ...prompt,
    attachments: [],
    files: prompt.files.map((file) => ({ name: file.name, mime: file.mime, data_base64: '' })),
    ...(prompt.media ? { media: clampPromptMedia(prompt.media) } : {}),
  };
}

export function capRunPrompts(prompts: Record<string, Outgoing>, keepRunId?: string): Record<string, Outgoing> {
  const ids = Object.keys(prompts);
  if (ids.length <= MAX_RETAINED_RUN_PROMPTS) return prompts;
  const next = { ...prompts };
  // 真正压到上限以内：正在启动的运行永远保留，多出的名额由下一条更旧的提示词补上。
  let excess = ids.length - MAX_RETAINED_RUN_PROMPTS;
  for (const id of ids) {
    if (excess <= 0) break;
    if (id === keepRunId) continue;
    delete next[id];
    excess -= 1;
  }
  return next;
}

/**
 * 有界化的最后一道闸门：任何写入 `run.events` 的路径都必须留在 {@link MAX_RUN_EVENTS} 以内，
 * 并同步 `eventsTruncated` / `droppedEventCount`，让 MessageThread 的「已丢弃 N 条」横幅真实生效。
 * `applyRuntimeEvent` 已做同样裁剪；这里保证未来新增的写入路径不会悄悄绕过上限。
 */
export function boundRunEvents(run: AgentRun): AgentRun {
  if (run.events.length <= MAX_RUN_EVENTS) return run;
  const { events, dropped } = trimRunEvents(run.events);
  const droppedEventCount = (run.droppedEventCount ?? 0) + dropped;
  return { ...run, events, droppedEventCount, eventsTruncated: true };
}

interface RunAttachFailureState {
  runs: AgentRun[];
  activeRunId: string | null;
  busy: boolean;
  paused: boolean;
  error: string;
  errorDetail: string | null;
}

/**
 * attachRun 失败后的 store 收口：重连超限/后端拒绝时把运行标成 failed、重算 busy/paused，
 * 并把「没有任何可渲染事件」的活动运行从 activeRunId 上摘下来，避免界面永远停在运行中。
 * 已经结束的运行不被失败标记改写（只重算派生字段）。
 */
export function runAttachFailureState(
  state: Pick<AtlasState, 'runs' | 'activeRunId'>,
  runId: string,
  error: { error: string; errorDetail: string | null },
  now: string = new Date().toISOString(),
): RunAttachFailureState {
  const target = state.runs.find((run) => run.id === runId);
  const runs = state.runs.map((run) => run.id === runId && !terminal.has(run.status) ? { ...run, status: 'failed' as const, updatedAt: now } : run);
  const failedActive = state.activeRunId === runId && target !== undefined && !terminal.has(target.status) && target.events.length === 0;
  const activeRunId = failedActive ? null : state.activeRunId;
  const active = runs.find((run) => run.id === activeRunId);
  return {
    runs,
    activeRunId,
    busy: runs.some((run) => !terminal.has(run.status)),
    paused: active?.status === 'paused',
    ...error,
  };
}

// -- 长会话有界化：消息分页 + 会话正文的 LRU 缓存 --
const MESSAGE_PAGE_SIZE = 100;
/**
 * 每页多取一条作为「探针」：返回 101 条就说明前面还有更早的消息，返回 ≤100 条就是到头了。
 * 探针本身留在服务端，翻页时按 oldest.id 重新取回，所以既不会重复渲染，也不会漏掉断档。
 */
const MESSAGE_LOOKAHEAD = 1;
const MESSAGE_FETCH_SIZE = MESSAGE_PAGE_SIZE + MESSAGE_LOOKAHEAD;
const MESSAGE_CACHE_LIMIT = 10;
/** 会话正文缓存的触达顺序（最旧在前）；只用于淘汰，不参与渲染。 */
const messageCacheOrder: string[] = [];
function touchMessageCache(conversationId: string) {
  const at = messageCacheOrder.indexOf(conversationId);
  if (at >= 0) messageCacheOrder.splice(at, 1);
  messageCacheOrder.push(conversationId);
}
/** 缓存的会话数超上限时淘汰最久没看的（正在看的永不淘汰）。 */
function pruneMessageCache(activeId: string) {
  while (messageCacheOrder.length > MESSAGE_CACHE_LIMIT) {
    const oldest = messageCacheOrder.find((id) => id !== activeId);
    if (!oldest) break;
    messageCacheOrder.splice(messageCacheOrder.indexOf(oldest), 1);
    useAtlasStore.setState((state) => {
      if (!(oldest in state.conversationMessages)) return state;
      const { [oldest]: _dropped, ...conversationMessages } = state.conversationMessages;
      const { [oldest]: _hasEarlier, ...messagesHasEarlier } = state.messagesHasEarlier;
      return { conversationMessages, messagesHasEarlier };
    });
  }
}

async function reloadMessages(conversationId: string) {
  // 只拉最新一页（后端契约：返回最新 limit 条，升序）；多取一条只用于判断"前面还有没有"，
  // 探针本身不进渲染列表，翻页时按 oldest.id 再取回来。
  const messages = await backend.getMessages(conversationId, { limit: MESSAGE_FETCH_SIZE });
  const hasEarlier = messages.length > MESSAGE_PAGE_SIZE;
  const visible = hasEarlier ? messages.slice(-MESSAGE_PAGE_SIZE) : messages;
  touchMessageCache(conversationId);
  pruneMessageCache(useAtlasStore.getState().activeConversationId);
  useAtlasStore.setState((state) => ({
    conversationMessages: { ...state.conversationMessages, [conversationId]: visible },
    messagesHasEarlier: { ...state.messagesHasEarlier, [conversationId]: hasEarlier },
  }));
}
const storageGet = (key: string) => { try { return localStorage.getItem(key); } catch { return null; } };
const storageSet = (key: string, value: string | null) => {
  try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch { /* storage unavailable */ }
};
const SUBTASK_UNREAD_KEY = 'atlas.subtask-unread';
const readSubtaskUnread = (): Record<string, string[]> => {
  try {
    const parsed: unknown = JSON.parse(storageGet(SUBTASK_UNREAD_KEY) ?? '{}');
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    return Object.fromEntries(Object.entries(parsed).flatMap(([key, value]) =>
      Array.isArray(value) ? [[key, value.filter((id): id is string => typeof id === 'string')]] : []));
  } catch { return {}; }
};
const readList = (key: string): string[] => {
  try {
    const value: unknown = JSON.parse(storageGet(key) ?? '[]');
    return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
  } catch { return []; }
};
const ACTIVE_SKILLS = 'atlas.active-skills';
const PROFILE = 'atlas.preference.profile';
const REASONING = 'atlas.preference.reasoning';
const FOLLOW_UP = 'atlas.preference.follow-up';
function readFollowUpMode(): FollowUpMode {
  const saved = storageGet(FOLLOW_UP);
  return saved === 'queue' || saved === 'redirect' || saved === 'steer' ? saved : 'steer';
}
// Pins and archives lived in localStorage before the backend stored them; migrated once on startup.
const LEGACY_PINNED = 'atlas.conversations.pinned';
const LEGACY_ARCHIVED = 'atlas.conversations.archived';
const DRAFT_WORKSPACE = 'atlas.conversations.draft-workspace';
const DRAFT_PROJECT = 'atlas.conversations.draft-project';
const DRAFT_ID = 'atlas.conversations.draft-id';
const CONVERSATION_MODELS = 'atlas.conversations.models';

const flags = (conversations: ConversationSummary[]) => ({
  pinned: conversations.filter((item) => item.pinned && !item.archived).map((item) => item.id),
  archived: conversations.filter((item) => item.archived).map((item) => item.id),
});

const RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000];
/** 后端刚起来时接口偶发失败：按退避重试，后端掉线（mock）就不再试。 */
async function withRetry<T>(load: () => Promise<T>): Promise<T> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await load();
    } catch (error) {
      if (attempt >= RETRY_DELAYS_MS.length || backend.mode !== 'backend') throw error;
      await new Promise((resolve) => setTimeout(resolve, RETRY_DELAYS_MS[attempt]));
    }
  }
}

/** Native desktop notification, only when Atlas is not what the user is looking at. */
function notifyDesktop(title: string, body: string, kind: NotificationKind, onClick: () => void, backgroundCompletion = false) {
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
  const focused = backgroundCompletion ? false : typeof document !== 'undefined' && document.hasFocus();
  if (!shouldNotify(kind, new Date(), focused)) return;
  const notification = new Notification(title, { body, silent: notificationIsSilent() });
  notification.onclick = () => { window.focus(); onClick(); notification.close(); };
}
const RUN_OUTCOME: Record<string, string> = localizeTable({ 'run.completed': '已完成', 'run.failed': '出错了', 'run.cancelled': '已停止' });
/**
 * 错误横幅的两行文案：`error` 是给用户看的中文主行，`errorDetail` 收原始报错（多为英文），
 * 在横幅的「详细信息」里展开。适配器抛的 BackendError 自带这一对；其它 Error 中文原样显示，
 * 英文的换成中文兜底、原文进详情。
 */
const errorPatch = (error: unknown, fallback: string): { error: string; errorDetail: string | null } => {
  if (error instanceof BackendError) return { error: error.message, errorDetail: error.detail ?? null };
  const raw = error instanceof Error ? error.message : '';
  if (raw && /[\u4e00-\u9fff]/.test(raw)) return { error: raw, errorDetail: null };
  return { error: fallback, errorDetail: raw || null };
};
/** 只要主文案的场合（如写进事件流的 run.failed 详情）。 */
const errorText = (error: unknown, fallback: string) => errorPatch(error, fallback).error;

// C6R: 「打开文件」请求的递增序号，保证同一文件重复打开也会触发订阅。
let fileOpenNonce = 0;

export const useAtlasStore = create<AtlasState>((set, get) => {
  let initializing: Promise<void> | null = null;
  /** Record a backend failure; network errors also flip the connection state. */
  const fail = (error: unknown, fallback: string) => set({ mode: backend.mode, connected: backend.mode === 'backend', ...errorPatch(error, fallback) });
  const patchConversation = (id: string, patch: Partial<ConversationSummary>) => set((state) => {
    const conversations = state.conversations.map((item) => item.id === id ? { ...item, ...patch } : item);
    return { conversations, ...flags(conversations) };
  });

  return {
    // Persistent-Atlas slices (agents/groups/channels/devices/localModels/automations).
    ...createPersistentSlice(set as unknown as SetPersistent, get as () => AtlasState),
    apiBaseUrl: backend.apiBaseUrl, providerBaseUrl: backend.apiBaseUrl, apiKeyConfigured: false, compressionModel: '', subagentsEnabled: true, subagentDefaultModel: '', subagentMaxConcurrent: 8, configLoaded: false, settingsBusy: false, connectionTest: null,
    mode: 'mock', connected: false, backendStarting: false, startupDetail: null, busy: false, paused: false, error: null, errorDetail: null,
    model: '', models: [], providers: [], reasoningStages: { enabled: false, planning: 'high', execution: 'medium', verification: 'high' }, tools: [], conversations: [], conversationsLoading: false, loadingMessagesConversationId: null, creatingConversation: false, draftWorkspace: storageGet(DRAFT_WORKSPACE), draftProjectId: storageGet(DRAFT_PROJECT), conversationMessages: {}, messagesHasEarlier: {}, loadingEarlierConversationId: null, activeConversationId: '', conversationModels: (() => { try { const v = JSON.parse(storageGet(CONVERSATION_MODELS) ?? '{}'); return v && typeof v === 'object' ? v as Record<string, string> : {}; } catch { return {}; } })(),
    runs: [], activeRunId: null, artifacts: [], skills: [], capabilities: [], activeSkills: readList(ACTIVE_SKILLS),
    queue: {}, queuePaused: {}, queuePauseReason: {}, queueEditLocks: {}, queueEditDrafts: {}, pendingSteers: {}, followUpMode: readFollowUpMode(), nextRunMode: 'act', pendingRunOverrides: null, answers: {},
    unread: [], subtaskUnread: readSubtaskUnread(), pinned: [], archived: [], runPrompts: {},
    profiles: [], recipes: [], customCommands: [], profileId: storageGet(PROFILE) ?? 'default',
    reasoningEffort: (['off', 'minimal', 'low', 'medium', 'high'].includes(storageGet(REASONING) ?? '') ? storageGet(REASONING) : '') as ReasoningEffort | '',
    worktreeRequests: {},
    initOpen: false, initBusy: false, initApplying: false, initError: null, initProposal: null,
    fileOpenRequest: null,
    pendingPluginContext: null,

    initialize: () => {
      if (initializing) return initializing;
      const firstLoad = !get().configLoaded;
      const selectedId = get().activeConversationId;
      initializing = (async () => {
      set({ conversationsLoading: true });
      const mode = await backend.initialize();
      set({ mode, connected: mode === 'backend', error: mode === 'mock' ? backend.availabilityError : null, errorDetail: null });
      if (mode === 'mock') {
        set({ conversationsLoading: false });
        return;
      }
      // 会话列表与配置/工具/技能分开加载、各自重试：后端刚重启时某个接口偶尔失败，
      // 以前 Promise.all 整批作废，会话列表就一直空着（且已连上不会再 initialize）。
      const extras = (async () => {
        const [configuration, toolList, skills, capabilities] = await Promise.allSettled([
          withRetry(() => backend.getConfiguration()), withRetry(() => backend.getTools()),
          withRetry(() => backend.getSkills()), withRetry(() => backend.getAgentCapabilities()),
        ]);
        if (configuration.status === 'fulfilled') {
          const config = configuration.value;
          const preferredModel = storageGet('atlas.preference.model');
          const model = mode === 'backend' ? config.current : preferredModel || config.current;
          set({ models: config.models, model, providerBaseUrl: config.gateway_base_url, apiKeyConfigured: config.api_key_configured, compressionModel: config.compression_model ?? '', subagentsEnabled: config.subagents_enabled ?? true, subagentDefaultModel: config.subagent_default_model || config.current, subagentMaxConcurrent: config.subagent_max_concurrent ?? 8, configLoaded: true });
        }
        if (toolList.status === 'fulfilled') set({ tools: toolList.value.tools });
        if (skills.status === 'fulfilled') set({ skills: skills.value });
        if (capabilities.status === 'fulfilled') set({ capabilities: capabilities.value });
        const failed = [configuration, toolList, skills, capabilities].find((result): result is PromiseRejectedResult => result.status === 'rejected');
        if (failed) fail(failed.reason, t("部分后端数据读取失败"));
        // Roles and recipes are extras; the app works without them if the backend predates them.
        const [profiles, recipes] = await Promise.all([backend.getProfiles().catch(() => []), backend.getRecipes().catch(() => [])]);
        set((state) => ({ profiles, recipes, profileId: profiles.some((profile) => profile.id === state.profileId) ? state.profileId : 'default' }));
        // Per-phase thinking budget (C5); older backends answer nothing and the default (off) stands.
        const stages = await backend.getReasoningStages().catch(() => null);
        if (stages) set({ reasoningStages: stages });
      })();
      try {
        const loaded = await withRetry(() => backend.getConversations());
        // Older conversations carry the backend's English placeholder title.
        const conversations = (await migrateLegacyFlags(loaded)).map((item) => item.title === 'New conversation' ? { ...item, title: t("新对话") } : item);
        set({ conversations, ...flags(conversations), conversationsLoading: false });
        const first = conversations.find((item) => !item.archived);
        if (firstLoad && first && !selectedId && !get().activeConversationId) await get().openConversation(first);
      } catch (error) {
        fail(error, t("无法读取会话列表"));
        set({ conversationsLoading: false });
      }
      await extras;
      })().finally(() => { initializing = null; });
      return initializing;
    },

    /** H8 §10.3/§10.4: 主进程转发的后端启动进度。ready 时若首轮 initialize 落在了
     * mock 模式（窗口先于后端就绪），自动重新拉取真实数据。 */
    applyStartupProgress: (progress) => {
      const starting = progress.phase === 'probing' || progress.phase === 'starting';
      set({ backendStarting: starting, startupDetail: progress.detail ?? null });
      if (progress.phase === 'ready' && !get().connected) {
        void get().initialize().then(() => {
          if (!get().connected && !get().backendStarting) void get().initialize();
        });
      }
    },

    openConversation: async (conversation) => {
      const previousId = get().activeConversationId;
      const previousRun = get().runs.find((item) => item.conversationId === previousId && !terminal.has(item.status));
      if (previousId && previousId !== conversation.id && get().conversations.some((item) => item.id === previousId)) {
        void backend.summarizeConversationBranch(previousId).catch(() => undefined);
      }
      const run = [...get().runs].reverse().find((item) => item.conversationId === conversation.id);
      if (previousRun && previousRun.conversationId !== conversation.id) {
        try { backend.controlRun(previousRun.id, 'run.background'); } catch { /* backend may already have completed the run */ }
      }
      if (run && !terminal.has(run.status)) {
        try { backend.controlRun(run.id, 'run.foreground'); } catch { /* reattach below will restore the live control channel */ }
      }
      if (!run || terminal.has(run.status)) void reattachActiveRun(conversation.id);
      set((state) => ({
        runs: state.runs.map((item) => item.conversationId === conversation.id ? { ...item, background: false }
          : item.conversationId === previousId && !terminal.has(item.status) ? { ...item, background: true } : item),
        activeConversationId: conversation.id, activeRunId: run?.id ?? null, loadingMessagesConversationId: null,
        error: null, errorDetail: null, paused: run?.status === 'paused', unread: state.unread.filter((id) => id !== conversation.id),
        subtaskUnread: (() => { const { [conversation.id]: _read, ...rest } = state.subtaskUnread; storageSet(SUBTASK_UNREAD_KEY, JSON.stringify(rest)); return rest; })(),
        model: state.conversationModels[conversation.id] ?? state.model,
      }));
      if (run && !terminal.has(run.status)) return;
      // 缓存过的会话先立刻显示上次的内容，刷新在后台进行，不再闪「正在载入」。
      if (!get().conversationMessages[conversation.id]) set({ loadingMessagesConversationId: conversation.id });
      touchMessageCache(conversation.id);
      pruneMessageCache(conversation.id);
      try {
        await reloadMessages(conversation.id);
      } catch (error) {
        if (get().activeConversationId === conversation.id) fail(error, t("无法读取对话历史"));
      } finally {
        if (get().loadingMessagesConversationId === conversation.id) set({ loadingMessagesConversationId: null });
      }
    },

    loadEarlier: async (conversationId) => {
      const state = get();
      if (state.loadingEarlierConversationId || state.messagesHasEarlier[conversationId] === false) return;
      const loaded = state.conversationMessages[conversationId];
      const oldest = loaded?.[0];
      if (!oldest?.id) return;
      set({ loadingEarlierConversationId: conversationId });
      try {
        // 多取一条：超出一页说明前面还有更早的；探针一并并入列表，避免 next page 与既有页之间出现缺口。
        const page = await backend.getMessages(conversationId, { limit: MESSAGE_FETCH_SIZE, beforeId: oldest.id });
        const hasEarlier = page.length > MESSAGE_PAGE_SIZE;
        touchMessageCache(conversationId);
        useAtlasStore.setState((current) => {
          const existing = current.conversationMessages[conversationId] ?? [];
          const known = new Set(existing.map((message) => message.id));
          const fresh = page.filter((message) => !known.has(message.id));
          return {
            conversationMessages: fresh.length ? { ...current.conversationMessages, [conversationId]: [...fresh, ...existing] } : current.conversationMessages,
            messagesHasEarlier: { ...current.messagesHasEarlier, [conversationId]: hasEarlier },
          };
        });
      } catch (error) {
        if (get().activeConversationId === conversationId) fail(error, t("无法读取更早的消息"));
      } finally {
        if (get().loadingEarlierConversationId === conversationId) set({ loadingEarlierConversationId: null });
      }
    },

    beginConversationDraft: (workspace, projectId) => {
      const nextWorkspace = workspace === undefined ? get().draftWorkspace : workspace;
      const nextProject = projectId === undefined ? null : projectId;
      storageSet(DRAFT_ID, null);
      storageSet(DRAFT_WORKSPACE, nextWorkspace);
      storageSet(DRAFT_PROJECT, nextProject);
      set({ activeConversationId: '', activeRunId: null, loadingMessagesConversationId: null, paused: false, error: null, errorDetail: null, draftWorkspace: nextWorkspace, draftProjectId: nextProject });
    },
    setDraftWorkspace: (workspace) => {
      storageSet(DRAFT_ID, null);
      storageSet(DRAFT_WORKSPACE, workspace);
      set({ draftWorkspace: workspace });
    },
    createConversation: async (title = '新对话') => {
      if (get().creatingConversation) return;
      set({ creatingConversation: true });
      try {
        const previousId = get().activeConversationId;
        if (previousId) await backend.summarizeConversationBranch(previousId).catch(() => undefined);
        let draftWorkspace = get().draftWorkspace;
        if (!draftWorkspace) {
          // A blank draft used to inherit a transient backend cwd on first send.
          // Give it a stable, per-draft directory and persist it before creating
          // the conversation so retries and repeated sends keep the same scope.
          let draftId = storageGet(DRAFT_ID);
          if (!draftId) {
            draftId = crypto.randomUUID();
            storageSet(DRAFT_ID, draftId);
          }
          const allocated = await api<{ workspace_path: string }>(
            backend.apiBaseUrl,
            `/api/projects/draft-workspaces/${encodeURIComponent(draftId)}`,
            { method: 'POST' },
          );
          draftWorkspace = allocated.workspace_path;
          storageSet(DRAFT_WORKSPACE, draftWorkspace);
          set({ draftWorkspace });
        }
        let conversation = await backend.createConversation(title);
        await backend.updateConversation(conversation.id, { workspace: draftWorkspace });
        conversation = { ...conversation, workspace: draftWorkspace };
        storageSet(DRAFT_WORKSPACE, null);
        storageSet(DRAFT_PROJECT, null);
        storageSet(DRAFT_ID, null);
        set((state) => ({
          conversations: [conversation, ...state.conversations.filter((item) => item.id !== conversation.id)],
          conversationMessages: { ...state.conversationMessages, [conversation.id]: [] },
          activeConversationId: conversation.id, activeRunId: null, paused: false, error: null, errorDetail: null, draftWorkspace: null, draftProjectId: null,
        }));
      } catch (error) {
        fail(error, t("无法创建新对话"));
      } finally {
        set({ creatingConversation: false });
      }
    },
    startProposedConversation: async (title, prompt, parentConversationId) => {
      const parent = get().conversations.find((item) => item.id === parentConversationId);
      const workspace = parent?.workspace || get().draftWorkspace || undefined;
      try {
        let conversation = await backend.createConversation(title.trim() || '后台任务', parentConversationId);
        if (workspace) {
          await backend.updateConversation(conversation.id, { workspace });
          conversation = { ...conversation, workspace };
        }
        set((state) => ({
          conversations: [conversation, ...state.conversations.filter((item) => item.id !== conversation.id)],
          conversationMessages: { ...state.conversationMessages, [conversation.id]: [] },
        }));
        startRun(conversation.id, { id: crypto.randomUUID(), content: prompt.trim(), attachments: [], files: [] });
        return conversation.id;
      } catch (error) {
        set(errorPatch(error, '无法启动后台会话'));
        return null;
      }
    },

    selectModel: async (model) => {
      const id = get().activeConversationId;
      const generation = (modelSelectionGeneration.get(id) ?? 0) + 1;
      modelSelectionGeneration.set(id, generation);
      const previous = modelSelectionTail.get(id) ?? Promise.resolve();
      const current = previous.catch(() => undefined).then(() => backend.selectModel(model));
      modelSelectionTail.set(id, current);
      try { await current;
        if (modelSelectionGeneration.get(id) !== generation) return;
        set((state) => {
          if (id && state.activeConversationId !== id) {
            const conversationModels = { ...state.conversationModels, [id]: model };
            storageSet(CONVERSATION_MODELS, JSON.stringify(conversationModels));
            return { conversationModels };
          }
          storageSet('atlas.preference.model', model);
          if (!id) return { model };
          const conversationModels = { ...state.conversationModels, [id]: model };
          storageSet(CONVERSATION_MODELS, JSON.stringify(conversationModels));
          return { model, conversationModels };
        });
      }
      catch (error) { fail(error, t("切换模型失败")); }
    },

    applySkill: (name) => set((state) => {
      const activeSkills = state.activeSkills.includes(name) ? state.activeSkills : [...state.activeSkills, name];
      storageSet(ACTIVE_SKILLS, JSON.stringify(activeSkills));
      return { activeSkills };
    }),
    removeSkill: (name) => set((state) => {
      const activeSkills = state.activeSkills.filter((item) => item !== name);
      storageSet(ACTIVE_SKILLS, JSON.stringify(activeSkills));
      return { activeSkills };
    }),
    refreshSkills: async () => {
      try { set({ skills: await backend.getSkills() }); }
      catch (error) { fail(error, t("读取技能库失败")); }
    },

    saveProviderSettings: async (baseUrl, apiKey) => {
      set({ settingsBusy: true, connectionTest: null });
      try {
        const configuration: ConfigurationResponse = await backend.updateConfiguration(baseUrl, apiKey, get().compressionModel);
        set({ providerBaseUrl: configuration.gateway_base_url, apiKeyConfigured: configuration.api_key_configured, models: configuration.models, model: configuration.current, compressionModel: configuration.compression_model ?? '', error: null, errorDetail: null });
        return true;
      } catch (error) {
        set(errorPatch(error, '保存 API 配置失败'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    saveSubagentSettings: async (enabled, defaultModel, maxConcurrent) => {
      set({ settingsBusy: true, error: null, errorDetail: null });
      try {
        const configuration = await backend.updateSubagentSettings(enabled, defaultModel, maxConcurrent);
        set({ subagentsEnabled: configuration.subagents_enabled ?? enabled, subagentDefaultModel: configuration.subagent_default_model ?? defaultModel, subagentMaxConcurrent: configuration.subagent_max_concurrent ?? maxConcurrent ?? get().subagentMaxConcurrent, error: null, errorDetail: null });
        return true;
      } catch (error) {
        set(errorPatch(error, '保存子 Agent 设置失败'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    saveCompressionModel: async (compressionModel) => {
      set({ settingsBusy: true, error: null, errorDetail: null });
      try {
        const configuration = await backend.updateConfiguration(
          get().providerBaseUrl, '', compressionModel,
        );
        set({ compressionModel: configuration.compression_model ?? '', error: null, errorDetail: null });
        return true;
      } catch (error) {
        set(errorPatch(error, '无法保存压缩模型'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    addCustomModel: async (model) => {
      set({ settingsBusy: true, connectionTest: null });
      try {
        const configuration = await backend.addCustomModel(model);
        set({ models: configuration.models, providerBaseUrl: configuration.gateway_base_url, apiKeyConfigured: configuration.api_key_configured, model: configuration.current, error: null, errorDetail: null });
        return true;
      } catch (error) {
        set(errorPatch(error, '保存模型配置失败'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    // -- C5: provider catalog, provider keys, custom-model edit/delete, reasoning stages --

    loadProviders: async () => {
      try { set({ providers: await backend.getProviders() }); }
      catch (error) { fail(error, t("无法读取服务商列表")); }
    },

    saveProviderConfig: async (providerId, baseUrl) => {
      try {
        await backend.updateProviderConfig(providerId, baseUrl);
        await get().loadProviders();
        return true;
      } catch (error) {
        set(errorPatch(error, '保存服务商设置失败'));
        return false;
      }
    },

    addProviderKey: async (providerId, secret, label) => {
      try {
        await backend.addProviderKey(providerId, secret, label || undefined);
        await get().loadProviders();
        return true;
      } catch (error) {
        set(errorPatch(error, '添加密钥失败'));
        return false;
      }
    },

    removeProviderKey: async (providerId, keyId) => {
      try {
        await backend.removeProviderKey(providerId, keyId);
        await get().loadProviders();
      } catch (error) { set(errorPatch(error, '删除密钥失败')); }
    },

    updateCustomModel: async (modelId, patch) => {
      set({ settingsBusy: true });
      try {
        await backend.updateCustomModel(modelId, patch);
        const list = await backend.getModels();
        set({ models: list.models, model: list.current, error: null, errorDetail: null });
        return true;
      } catch (error) {
        set(errorPatch(error, '修改模型失败'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    deleteCustomModel: async (modelId) => {
      set({ settingsBusy: true });
      try {
        await backend.deleteCustomModel(modelId);
        const list = await backend.getModels();
        // Deleting the selected model makes the backend fall back to the first model in the list.
        set((state) => ({ models: list.models, model: state.model === modelId ? list.current : state.model, error: null, errorDetail: null }));
        return true;
      } catch (error) {
        set(errorPatch(error, '删除模型失败'));
        return false;
      } finally { set({ settingsBusy: false }); }
    },

    saveReasoningStages: async (config) => {
      set({ reasoningStages: config });
      try {
        set({ reasoningStages: await backend.saveReasoningStages(config), error: null, errorDetail: null });
      } catch (error) { fail(error, t("思考量分配没能保存")); }
    },

    testModelConnection: async (model) => {
      set({ settingsBusy: true, connectionTest: null });
      try {
        const result = await backend.testConnection(model);
        set({ connectionTest: { ok: result.ok, message: result.message }, error: null, errorDetail: null });
      } catch (error) {
        set({ connectionTest: { ok: false, message: errorText(error, t("连接测试失败")) } });
      } finally { set({ settingsBusy: false }); }
    },

    createRun: (conversationId, title) => {
      const timestamp = new Date().toISOString();
      const run: AgentRun = { id: crypto.randomUUID(), conversationId, title, status: 'planning', phase: 'planning', startedAt: timestamp, updatedAt: timestamp, lastEventSequence: 0, events: [] };
      // A queued message can start in a conversation the user is not looking at; don't pull the view over to it.
      set((state) => {
        const mapped = [...state.runs, run];
        const runs = pruneRuns(mapped, run.id);
        let artifacts = state.artifacts;
        let runPrompts = state.runPrompts;
        if (runs.length !== mapped.length) {
          // LRU 淘汰的运行同时释放它的可重试提示词与产物，避免有界化只砍 runs、留下引用孤岛。
          const kept = new Set(runs.map((item) => item.id));
          const dropped = mapped.filter((item) => !kept.has(item.id));
          const droppedIds = new Set(dropped.map((item) => item.id));
          runPrompts = { ...runPrompts };
          for (const id of droppedIds) delete runPrompts[id];
          artifacts = artifacts.filter((artifact) => !artifact.runId || !droppedIds.has(artifact.runId));
        }
        return state.activeConversationId === conversationId
          ? { runs, artifacts, runPrompts, activeRunId: run.id, busy: true, paused: false, error: null, errorDetail: null }
          : { runs, artifacts, runPrompts, busy: true };
      });
      return run;
    },

    appendEvent: (event) => {
      set((state) => {
        const current = state.runs.find((run) => run.id === event.runId);
        if (!current) return state;
        // 双保险：即使未来的 reducer 少裁一刀，store 写回前仍会把 run.events 拉回上限。
        const updated = boundRunEvents(applyRuntimeEvent(current, event));
        if (updated === current) return state;
        let artifacts = state.artifacts;
        if (event.type === 'artifact.updated') {
          const data = event.data;
          const artifact: Artifact = {
            id: String(data.artifact_id ?? event.id), runId: event.runId,
            type: (['file', 'report', 'patch', 'image'].includes(String(data.artifact_type)) ? data.artifact_type : 'file') as Artifact['type'],
            name: String(data.name ?? data.path ?? 'Artifact'), path: typeof data.path === 'string' ? data.path : undefined,
            summary: String(data.summary ?? data.change ?? ''), createdAt: event.timestamp,
          };
          artifacts = [...state.artifacts.filter((item) => item.id !== artifact.id), artifact];
        }
        let pendingSteers = state.pendingSteers;
        if (event.type === 'run.steered') {
          pendingSteers = { ...pendingSteers, [event.runId]: (pendingSteers[event.runId] ?? []).filter((item) => item.id !== event.data.event_id) };
        }
        const mappedRuns = state.runs.map((run) => run.id === event.runId ? updated : run);
        const runs = pruneRuns(mappedRuns, state.activeRunId);
        let runPrompts = state.runPrompts;
        if (runs.length !== mappedRuns.length) {
          const keptRunIds = new Set(runs.map((run) => run.id));
          const droppedRuns = new Set(mappedRuns.filter((run) => !keptRunIds.has(run.id)).map((run) => run.id));
          artifacts = artifacts.filter((artifact) => !artifact.runId || !droppedRuns.has(artifact.runId));
          runPrompts = { ...runPrompts };
          for (const id of droppedRuns) delete runPrompts[id];
        }
        artifacts = pruneArtifacts(artifacts);
        if (terminal.has(updated.status) && runPrompts[event.runId]) {
          // 运行结束后释放大载荷：提示词只留可重试的文本与元信息。
          runPrompts = { ...runPrompts, [event.runId]: slimPrompt(runPrompts[event.runId]) };
        }
        const active = runs.find((run) => run.id === state.activeRunId);
        return { runs, artifacts, pendingSteers, runPrompts, busy: runs.some((run) => !terminal.has(run.status)), paused: active?.status === 'paused' };
      });
      const run = get().getRun(event.runId);
      if (!run) return;
      // Projection cache: every WS event is a delta once a snapshot exists for the conversation.
      // A gap (dropped/reordered event) is recovered immediately from the run's full event tail,
      // which is the same source a reconnect snapshot would use.
      const projectionConversationId = run.conversationId;
      if (conversationProjectionStore.has(projectionConversationId)) {
        const projectionEpoch = projectionEpochForRunId(run.id);
        const projectionResult = conversationProjectionStore.applyDelta(projectionConversationId, event, {
          seq: event.sequence,
          epoch: projectionEpoch,
        });
        if (projectionResult === 'gap' || projectionResult === 'epoch-change') {
          const projectedMessages = conversationProjectionStore.getSnapshot(projectionConversationId)
            .messages.map((message) => message.message);
          conversationProjectionStore.applySnapshot(projectionConversationId, {
            messages: projectedMessages,
            run: projectionRunFromAgentRun(run),
          }, { seq: run.lastEventSequence, epoch: projectionEpoch });
        }
      }
      if (['run.started', 'run.paused', 'run.resumed', 'input.required', 'approval.required', 'run.completed', 'run.failed', 'run.cancelled'].includes(event.type)) {
        window.dispatchEvent(new Event('atlas:session-status-activity'));
      }
      if (event.type === 'session.title' && event.data.accepted === true && typeof event.data.title === 'string') {
        patchConversation(run.conversationId, { title: event.data.title });
      }
      const title = get().conversations.find((item) => item.id === run.conversationId)?.title ?? run.title;
      const childId = typeof event.data.subtask_id === 'string' ? event.data.subtask_id : '';
      const background = run.background || run.conversationId !== get().activeConversationId
        || (typeof document !== 'undefined' && !document.hasFocus());
      if (childId && background && ['subtask.started', 'subtask.progress', 'subtask.output', 'subtask.completed', 'subtask.group_completed', 'subtask.background_completed'].includes(event.type)) {
        set((state) => {
          const ids = state.subtaskUnread[run.conversationId] ?? [];
          if (ids.includes(childId)) return {};
          const subtaskUnread = { ...state.subtaskUnread, [run.conversationId]: [...ids, childId] };
          storageSet(SUBTASK_UNREAD_KEY, JSON.stringify(subtaskUnread));
          return { subtaskUnread };
        });
      }
      if (event.type === 'subtask.background_completed' && childId && background) {
        const summary = typeof event.data.summary === 'string' ? event.data.summary : '后台子任务已完成。';
        const childTitle = typeof event.data.title === 'string' ? event.data.title : childId;
        notifyDesktop(t(`Atlas 子任务完成：${childTitle}`), `${title} · ${summary}`.slice(0, 240), 'completion', () => {
          const conversation = get().conversations.find((item) => item.id === run.conversationId);
          if (conversation) void get().openConversation(conversation).then(() => {
            setTimeout(() => window.dispatchEvent(new CustomEvent('atlas:open-subtask', { detail: { subtaskId: childId } })), 80);
          });
        }, true);
      }
      if (event.type === 'approval.required' || event.type === 'input.required' || event.type === 'run.plan.proposed' || event.type === 'rules.trust_required') {
        const heading = event.type === 'input.required' ? 'Atlas 有个问题要问你' : event.type === 'run.plan.proposed' ? 'Atlas 的计划等你确认' : event.type === 'rules.trust_required' ? '要不要信任这个目录的规则文件？' : 'Atlas 需要你确认';
        notifyDesktop(heading, title, event.type === 'input.required' ? 'question' : 'approval', () => {
          const conversation = get().conversations.find((item) => item.id === run.conversationId);
          if (conversation) void get().openConversation(conversation); else get().setActiveRun(run.id);
        });
      }
      if (event.type === 'run.completed' || event.type === 'run.failed' || event.type === 'run.cancelled') {
        const background = run.conversationId !== get().activeConversationId || (typeof document !== 'undefined' && !document.hasFocus());
        if (background) set((state) => ({ unread: state.unread.includes(run.conversationId) ? state.unread : [...state.unread, run.conversationId] }));
        const notificationKind: NotificationKind = event.type === 'run.completed' ? 'completion' : event.type === 'run.failed' ? 'failure' : 'background';
        notifyDesktop(`Atlas ${RUN_OUTCOME[event.type]}`, title, notificationKind, () => {
          const conversation = get().conversations.find((item) => item.id === run.conversationId);
          if (conversation) void get().openConversation(conversation);
        });
        // Steers the run never picked up are not lost: they run next, ahead of anything queued.
        const unconfirmed = get().pendingSteers[run.id] ?? [];
        if (unconfirmed.length) {
          set((state) => {
            const { [run.id]: _dropped, ...pendingSteers } = state.pendingSteers;
            return { pendingSteers, queue: { ...state.queue, [run.conversationId]: [...unconfirmed, ...(state.queue[run.conversationId] ?? [])] } };
          });
        }
        dispatchQueue(run.conversationId);
        void reloadMessages(run.conversationId).catch((error) => fail(error, t("无法读取对话历史")));
        // The run may have created a worktree or remembered a directory for the conversation.
        void get().refreshConversations();
      }
    },

    getRun: (runId) => get().runs.find((run) => run.id === runId),
    addArtifact: (artifact) => set((state) => ({ artifacts: pruneArtifacts([...state.artifacts.filter((item) => item.id !== artifact.id), artifact]) })),
    setActiveRun: (runId) => {
      const run = get().runs.find((item) => item.id === runId);
      if (run && !terminal.has(run.status)) {
        try { backend.controlRun(run.id, 'run.foreground'); } catch { /* notification can arrive after the run closed */ }
      }
      set((state) => ({ runs: state.runs.map((item) => item.id === runId ? { ...item, background: false }
        : item.conversationId === state.activeConversationId && !terminal.has(item.status) ? { ...item, background: true } : item),
      activeRunId: runId, activeConversationId: run?.conversationId ?? state.activeConversationId, paused: run?.status === 'paused' }));
    },
    setRunBackground: (runId, background) => {
      const run = get().getRun(runId);
      if (!run || terminal.has(run.status)) return;
      try { backend.controlRun(runId, background ? 'run.background' : 'run.foreground'); }
      catch (error) { set(errorPatch(error, '后台运行状态切换失败')); }
      set((state) => ({
        runs: state.runs.map((item) => item.id === runId ? { ...item, background } : item),
        ...(background && state.activeRunId === runId ? { activeRunId: null, paused: false } : {}),
      }));
    },
    removeRun: (runId) => set((state) => {
      const runs = state.runs.filter((run) => run.id !== runId);
      const activeRunId = state.activeRunId === runId ? null : state.activeRunId;
      const active = runs.find((run) => run.id === activeRunId);
      const { [runId]: _prompt, ...runPrompts } = state.runPrompts;
      const { [runId]: _steers, ...pendingSteers } = state.pendingSteers;
      return { runs, artifacts: state.artifacts.filter((artifact) => artifact.runId !== runId), activeRunId, runPrompts, pendingSteers, busy: runs.some((run) => !terminal.has(run.status)), paused: active?.status === 'paused' };
    }),

    sendMessage: async (content, attachments = [], files = [], refs, profileId, agentId, messageSkills, composer) => {
      const pendingContext = get().pendingPluginContext;
      const base = content.trim() || (attachments.length || files.length ? '请查看附件。' : refs?.quotes?.length ? '请结合引用的消息回答。' : '');
      // A plugin page's updateModelContext applies to the next user message only.
      const message = pendingContext?.text ? `[插件上下文]\n${pendingContext.text}\n[/插件上下文]\n\n${base}` : base;
      if (!message) return;
      if (pendingContext) set({ pendingPluginContext: null });
      if (typeof Notification !== 'undefined' && Notification.permission === 'default') void Notification.requestPermission().catch(() => undefined);
      if (!get().activeConversationId) await get().createConversation(message.slice(0, 40) || '新对话');
      const conversationId = get().activeConversationId;
      if (!conversationId) return;
      const state = get();
      const activeConversation = state.conversations.find((entry) => entry.id === state.activeConversationId);
      const editedDraft = state.queueEditDrafts[conversationId];
      const item: QueuedMessage = { ...(editedDraft ?? {} as QueuedMessage), id: editedDraft?.id ?? crypto.randomUUID(), content: message, attachments: [...attachments], files: files.map((file) => ({ ...file })), ...(composer && composer.text !== undefined ? { composerText: composer.text } : {}), ...(composer?.mentions?.length ? { composerMentions: composer.mentions } : {}), model: editedDraft?.model ?? state.conversationModels[state.activeConversationId] ?? state.model, reasoningEffort: editedDraft?.reasoningEffort ?? state.reasoningEffort, permissionMode: editedDraft?.permissionMode ?? activeConversation?.permission_mode ?? 'full_access', runMode: editedDraft?.runMode ?? state.nextRunMode, ...(refs && (refs.files.length || refs.conversations.length || refs.quotes?.length) ? { refs: structuredClone(refs) } : editedDraft?.refs ? { refs: editedDraft.refs } : {}), ...(messageSkills?.length ? { messageSkills: [...new Set(messageSkills)] } : {}), ...(profileId ? { profileId } : {}), ...(agentId ? { agentId } : {}) };
      // Every nonterminal run (planning/running/paused/waiting/approval) follows the selected
      // steer/redirect/queue policy; approval and input cards still use their dedicated reply actions.
      const running = activeRunFor(conversationId);
      if (running) {
        // Attachments can't join a run in flight, so those always wait for the next run.
        if (!editedDraft && get().followUpMode !== 'queue' && !attachments.length && !files.length && !item.refs && !item.profileId && steer(running, item, get().followUpMode === 'redirect')) return;
        set((state) => { const { [conversationId]: _draft, ...queueEditDrafts } = state.queueEditDrafts; const { [conversationId]: _lock, ...queueEditLocks } = state.queueEditLocks; return { queue: { ...state.queue, [conversationId]: [...(state.queue[conversationId] ?? []), item] }, queueEditDrafts, queueEditLocks }; });
        return;
      }
      set((state) => { const { [conversationId]: _lock, ...queueEditLocks } = state.queueEditLocks; const { [conversationId]: _draft, ...queueEditDrafts } = state.queueEditDrafts; return { queueEditLocks, queueEditDrafts }; });
      await startRun(conversationId, item);
    },

    approve: (eventId) => respondToApproval(eventId, 'allow_once'),
    reject: (eventId) => respondToApproval(eventId, 'deny'),
    respondToApproval: (eventId, choice, reason) => respondToApproval(eventId, choice, reason),
    answerInput: (runId, eventId, text) => {
      try {
        backend.respondToInput(runId, eventId, text);
        set((state) => ({ answers: capAnswers({ ...state.answers, [eventId]: text }) }));
      } catch (error) { set(errorPatch(error, '回答没有送达')); }
    },
    trustRules: (runId, eventId, trust) => {
      try {
        backend.trustRules(runId, eventId, trust);
        set((state) => ({ answers: capAnswers({ ...state.answers, [eventId]: trust ? 'trusted' : 'declined' }) }));
      } catch (error) { set(errorPatch(error, '没能回复')); }
    },
    setPermissionMode: (conversationId, mode) => get().setConversationSettings(conversationId, { permission_mode: mode }),
    setConversationSettings: (conversationId, patch) => {
      patchConversation(conversationId, patch);
      void backend.updateConversation(conversationId, patch).catch((error) => set(errorPatch(error, '对话设置没能保存')));
    },
    approvePlan: (runId, eventId, edits = '') => {
      try {
        backend.approvePlan(runId, eventId, edits.trim());
        set((state) => ({ answers: capAnswers({ ...state.answers, [eventId]: edits.trim() || 'approved' }) }));
      } catch (error) { set(errorPatch(error, '没能批准计划')); }
    },

    togglePaused: () => {
      const runId = get().activeRunId;
      const run = runId ? get().getRun(runId) : undefined;
      if (!run || terminal.has(run.status)) return;
      try { backend.controlRun(run.id, run.status === 'paused' ? 'run.resume' : 'run.pause'); }
      catch (error) { set(errorPatch(error, '运行控制请求失败')); }
    },
    stopTask: () => { if (get().activeRunId) get().stopRun(get().activeRunId!); },
    stopRun: (runId) => {
      const run = get().getRun(runId);
      if (!run) return;
      if (get().queue[run.conversationId]?.length || get().pendingSteers[run.id]?.length) {
        set((state) => ({ queuePaused: { ...state.queuePaused, [run.conversationId]: true }, queuePauseReason: { ...state.queuePauseReason, [run.conversationId]: 'stopped' } }));
      }
      try { backend.cancelRun(run.id); }
      catch (error) { set(errorPatch(error, '停止请求失败')); }
    },
    dismissError: () => set({ error: null, errorDetail: null }),
    setFollowUpMode: (followUpMode) => { storageSet(FOLLOW_UP, followUpMode); set({ followUpMode }); },
    setNextRunMode: (nextRunMode) => set({ nextRunMode }),
    setPendingRunOverrides: (pendingRunOverrides) => set({ pendingRunOverrides }),

    removeQueued: (conversationId, id) => set((state) => {
      const rest = (state.queue[conversationId] ?? []).filter((item) => item.id !== id);
      return { queue: { ...state.queue, [conversationId]: rest }, queuePaused: rest.length ? state.queuePaused : { ...state.queuePaused, [conversationId]: false } };
    }),
    takeQueued: (conversationId, id) => {
      const item = get().queue[conversationId]?.find((entry) => entry.id === id);
      if (item) {
        set((state) => ({
          queue: { ...state.queue, [conversationId]: (state.queue[conversationId] ?? []).filter((entry) => entry.id !== id) },
          queueEditLocks: { ...state.queueEditLocks, [conversationId]: id },
          queueEditDrafts: { ...state.queueEditDrafts, [conversationId]: item },
        }));
      }
      return item;
    },
    moveQueued: (conversationId, id, beforeId) => set((state) => {
      const items = state.queue[conversationId] ?? [];
      const moving = items.find((item) => item.id === id);
      if (!moving || (beforeId !== null && beforeId === id)) return {};
      const rest = items.filter((item) => item.id !== id);
      const index = beforeId === null ? rest.length : rest.findIndex((item) => item.id === beforeId);
      if (index < 0) return {};
      const next = [...rest.slice(0, index), moving, ...rest.slice(index)];
      return { queue: { ...state.queue, [conversationId]: next } };
    }),
    restoreQueued: (conversationId, item, index) => set((state) => {
      const items = state.queue[conversationId] ?? [];
      if (items.some((entry) => entry.id === item.id)) return {};
      const at = Math.max(0, Math.min(items.length, index));
      const { [conversationId]: _lock, ...queueEditLocks } = state.queueEditLocks;
      const { [conversationId]: _draft, ...queueEditDrafts } = state.queueEditDrafts;
      return { queue: { ...state.queue, [conversationId]: [...items.slice(0, at), item, ...items.slice(at)] }, queueEditLocks, queueEditDrafts };
    }),
    editQueuedSettings: (conversationId, model, permissionMode, runMode) => set((state) => ({
      queue: { ...state.queue, [conversationId]: (state.queue[conversationId] ?? []).map((item) => item.dispatched ? item : { ...item, ...(model ? { model } : {}), ...(permissionMode ? { permissionMode } : {}), ...(runMode ? { runMode } : {}) }) },
    })),
    lockQueueEdit: (conversationId, itemId) => set((state) => ({ queueEditLocks: { ...state.queueEditLocks, ...(itemId ? { [conversationId]: itemId } : Object.fromEntries(Object.entries(state.queueEditLocks).filter(([key]) => key !== conversationId))) } })),
    cancelQueueEdit: (conversationId) => {
      const draft = get().queueEditDrafts[conversationId];
      set((state) => {
        const { [conversationId]: _lock, ...queueEditLocks } = state.queueEditLocks;
        const { [conversationId]: _draft, ...queueEditDrafts } = state.queueEditDrafts;
        const items = state.queue[conversationId] ?? [];
        return {
          queue: draft && !items.some((item) => item.id === draft.id)
            ? { ...state.queue, [conversationId]: [...items, { ...draft, dispatched: false }] }
            : state.queue,
          queueEditLocks, queueEditDrafts,
        };
      });
      dispatchQueue(conversationId);
    },
    sendQueuedNow: async (conversationId, id) => {
      const items = get().queue[conversationId] ?? [];
      const item = items.find((entry) => entry.id === id);
      if (!item || item.dispatched) return;
      set((state) => ({ queue: { ...state.queue, [conversationId]: [{ ...item, dispatched: true }, ...items.filter((entry) => entry.id !== id)] }, queuePaused: { ...state.queuePaused, [conversationId]: false }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: undefined } }));
      // Interrupt the current run; its terminal event dispatches the queue.
      const running = activeRunFor(conversationId);
      try {
        if (running) backend.cancelRun(running.id);
        else {
          set((state) => ({ queuePaused: { ...state.queuePaused, [conversationId]: false }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: undefined } }));
          dispatchQueue(conversationId);
        }
      } catch (error) {
        set((state) => ({ ...errorPatch(error, '停止请求失败'), queue: { ...state.queue, [conversationId]: items }, queuePaused: { ...state.queuePaused, [conversationId]: true }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: 'error' } }));
      }
    },
    sendNow: async (content, attachments = [], files = [], refs, composer) => {
      const message = content.trim() || (attachments.length || files.length ? '请查看附件。' : refs?.quotes?.length ? '请结合引用的消息回答。' : '');
      if (!message) return;
      const conversationId = get().activeConversationId;
      if (!conversationId || !activeRunFor(conversationId)) { await get().sendMessage(message, attachments, files, refs, undefined, undefined, undefined, composer); return; }
      const state = get();
      const activeConversation = state.conversations.find((entry) => entry.id === conversationId);
      const item: QueuedMessage = { id: crypto.randomUUID(), content: message, attachments: [...attachments], files: files.map((file) => ({ ...file })), ...(composer && composer.text !== undefined ? { composerText: composer.text } : {}), ...(composer?.mentions?.length ? { composerMentions: composer.mentions } : {}), model: state.conversationModels[conversationId] ?? state.model, reasoningEffort: state.reasoningEffort, permissionMode: activeConversation?.permission_mode ?? 'full_access', runMode: state.nextRunMode,
        ...(refs && (refs.files.length || refs.conversations.length || refs.quotes?.length) ? { refs } : {}) };
      set((state) => ({ queue: { ...state.queue, [conversationId]: [item, ...(state.queue[conversationId] ?? [])] },
        queuePaused: { ...state.queuePaused, [conversationId]: false }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: undefined } }));
      const running = activeRunFor(conversationId);
      if (running) { try { backend.cancelRun(running.id); } catch (error) { set(errorPatch(error, '停止请求失败')); } }
      else dispatchQueue(conversationId);
    },
    submitTodos: (conversationId, todos) => {
      const running = activeRunFor(conversationId);
      const content = todoEditMessage(todos, Boolean(running));
      if (running) return steer(running, { id: crypto.randomUUID(), content, attachments: [], files: [] });
      void get().sendMessage(content);
      return true;
    },
    steerQueued: (conversationId, id) => {
      const running = activeRunFor(conversationId);
      const item = get().queue[conversationId]?.find((entry) => entry.id === id);
      if (!running || !item || item.attachments.length || item.files.length || item.refs || item.profileId || item.agentId) return;
      get().removeQueued(conversationId, id);
      if (!steer(running, item)) set((state) => ({ queue: { ...state.queue, [conversationId]: [item, ...(state.queue[conversationId] ?? [])] } }));
    },
    resumeQueue: (conversationId) => {
      set((state) => ({ queuePaused: { ...state.queuePaused, [conversationId]: false }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: undefined } }));
      dispatchQueue(conversationId);
    },
    pauseQueue: (conversationId) => set((state) => ({ queuePaused: { ...state.queuePaused, [conversationId]: true }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: 'manual' } })),
    retryRun: (runId) => {
      const run = get().getRun(runId);
      const prompt = get().runPrompts[runId];
      if (!run || !prompt || !terminal.has(run.status)) return;
      // 大附件在运行开始后已释放（runPrompts 只留元信息）；重试只带仍可用的文件载荷。
      const retryable: Outgoing = { ...prompt, files: prompt.files.filter((file) => Boolean(file.data_base64)) };
      void startRun(run.conversationId, { id: crypto.randomUUID(), ...retryable });
    },

    renameConversation: async (id, title) => {
      const next = title.trim();
      if (!next) return;
      try {
        await backend.renameConversation(id, next);
        patchConversation(id, { title: next });
      } catch (error) { set(errorPatch(error, '改名失败')); }
    },
    deleteConversation: async (id) => {
      const running = activeRunFor(id);
      try {
        if (running) backend.cancelRun(running.id);
        await backend.deleteConversation(id);
        const cacheAt = messageCacheOrder.indexOf(id);
        if (cacheAt >= 0) messageCacheOrder.splice(cacheAt, 1);
        set((state) => {
          const { [id]: _messages, ...conversationMessages } = state.conversationMessages;
          const { [id]: _queue, ...queue } = state.queue;
          const { [id]: _subtaskUnread, ...subtaskUnread } = state.subtaskUnread;
          storageSet(SUBTASK_UNREAD_KEY, JSON.stringify(subtaskUnread));
          const conversations = state.conversations.filter((item) => item.id !== id);
          const wasActive = state.activeConversationId === id;
          return {
            conversations, ...flags(conversations), conversationMessages, queue,
            unread: state.unread.filter((item) => item !== id), subtaskUnread,
            activeConversationId: wasActive ? '' : state.activeConversationId, activeRunId: wasActive ? null : state.activeRunId,
          };
        });
      } catch (error) { set(errorPatch(error, '删除对话失败')); }
    },
    removeDeletedConversations: (ids) => {
      const removed = new Set(ids);
      for (const id of removed) {
        const cacheAt = messageCacheOrder.indexOf(id);
        if (cacheAt >= 0) messageCacheOrder.splice(cacheAt, 1);
      }
      set((state) => {
        const conversationMessages = { ...state.conversationMessages };
        const queue = { ...state.queue };
        const subtaskUnread = { ...state.subtaskUnread };
        for (const id of removed) {
          delete conversationMessages[id]; delete queue[id]; delete subtaskUnread[id];
        }
        storageSet(SUBTASK_UNREAD_KEY, JSON.stringify(subtaskUnread));
        const conversations = state.conversations.filter((item) => !removed.has(item.id));
        return {
          conversations, ...flags(conversations), conversationMessages, queue,
          unread: state.unread.filter((id) => !removed.has(id)), subtaskUnread,
          activeConversationId: removed.has(state.activeConversationId) ? '' : state.activeConversationId,
          activeRunId: removed.has(state.activeConversationId) ? null : state.activeRunId,
        };
      });
    },
    togglePinned: (id) => {
      const pinned = !get().conversations.find((item) => item.id === id)?.pinned;
      patchConversation(id, { pinned });
      void backend.updateConversation(id, { pinned }).catch((error) => { patchConversation(id, { pinned: !pinned }); set(errorPatch(error, '置顶没有保存')); });
    },
    toggleArchived: (id) => {
      const current = get().conversations.find((item) => item.id === id);
      const patch = current?.archived ? { archived: false } : { archived: true, pinned: false };
      const undo = { archived: Boolean(current?.archived), pinned: Boolean(current?.pinned) };
      patchConversation(id, patch);
      // 返回真实落盘结果，菜单和批量动作才能显示准确的行级 toast。
      return backend.updateConversation(id, patch).then(() => true).catch((error) => {
        patchConversation(id, undo);
        set(errorPatch(error, '归档没有保存'));
        return false;
      });
    },
    setConversationUnread: (id, unread) => set((state) => ({
      unread: unread
        ? state.unread.includes(id) ? state.unread : [...state.unread, id]
        : state.unread.filter((item) => item !== id),
    })),
    exportConversation: async (id, format = 'json', open = false) => {
      const conversation = get().conversations.find((item) => item.id === id);
      try {
        // 导出要完整历史：按 before_id 一页页往前翻到头（后端单页上限 1000）。
        const batches: ConversationMessage[][] = [];
        let beforeId: string | undefined;
        for (let page = 0; page < 200; page++) {
          const loaded = await backend.getMessages(id, { limit: 1000, ...(beforeId ? { beforeId } : {}) });
          if (!loaded.length) break;
          batches.push(loaded);
          beforeId = loaded[0]?.id;
          if (loaded.length < 1000) break;
        }
        const messages = batches.reverse().flat();
        const safeTitle = (conversation?.title ?? id).replace(/[\\/:*?"<>|\s]+/g, '-').slice(0, 60);
        let payload: string;
        let mime: string;
        let extension = format;
        if (format === 'md') {
          const title = conversation?.title ?? '对话';
          const body = messages.map((message) => `## ${message.role}\n\n${message.content}${message.metadata ? `\n\n\`\`\`json\n${JSON.stringify(message.metadata, null, 2)}\n\`\`\`` : ''}`).join('\n\n');
          payload = `# ${title}\n\n> Atlas transcript schema v1 · ${new Date().toISOString()}\n\n${body}\n`; mime = 'text/markdown';
        } else if (format === 'jsonl') {
          extension = 'jsonl'; mime = 'application/x-ndjson';
          payload = [{ type: 'transcript.start', schema: 'atlas.transcript.v1', exported_at: new Date().toISOString(), conversation: conversation ?? { id } },
            ...messages.map((message) => ({ type: 'message', ...message })),
            { type: 'transcript.end', message_count: messages.length }].map((item) => JSON.stringify(item)).join('\n') + '\n';
        } else if (format === 'html') {
          extension = 'html'; mime = 'text/html';
          const escape = (value: unknown) => String(value ?? '').replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]!));
          payload = `<!doctype html><meta charset="utf-8"><title>${escape(conversation?.title ?? id)}</title><style>body{font:15px/1.6 system-ui;max-width:900px;margin:40px auto;padding:0 20px;color:#222}article{border-bottom:1px solid #ddd;padding:16px 0}pre{white-space:pre-wrap;background:#f5f5f5;padding:12px}</style><h1>${escape(conversation?.title ?? 'Atlas 会话')}</h1><p>Atlas transcript schema v1 · ${new Date().toISOString()}</p>${messages.map((message) => `<article><b>${escape(message.role)}</b><pre>${escape(message.content)}</pre>${message.metadata ? `<details><summary>工具调用与事件元数据</summary><pre>${escape(JSON.stringify(message.metadata, null, 2))}</pre></details>` : ''}</article>`).join('')}`;
        } else {
          extension = 'json'; mime = 'application/json'; payload = JSON.stringify({ schema: 'atlas.transcript.v1', exported_at: new Date().toISOString(), conversation: conversation ?? { id }, messages }, null, 2);
        }
        if (open && window.atlasDesktop?.openMessageEditor) await window.atlasDesktop.openMessageEditor(payload);
        else download(`atlas-${safeTitle}.${extension}`, payload, mime);
      } catch (error) { set(errorPatch(error, '导出失败')); }
    },
    // The backend remembers the directory once a run uses it; until then it rides along with run.start.
    setWorkspace: (conversationId, workspace) => {
      if (workspace) get().setConversationSettings(conversationId, { workspace });
      else patchConversation(conversationId, { workspace });
    },
    editMessage: async (messageId, content, attachments = [], files = [], refs, composer, options) => {
      const conversationId = get().activeConversationId;
      const hasRefs = Boolean(refs && (refs.files.length || refs.conversations.length || refs.quotes?.length));
      if (!conversationId || activeRunFor(conversationId)
          || (!content.trim() && !attachments.length && !files.length && !hasRefs)) return null;
      try {
        // Editing normally truncates the old turn. With `rewindFiles`, the same
        // operation goes through the rewind endpoint so the workspace returns to
        // the checkpoint of the edited turn before the replacement run starts.
        const rewind = options?.rewindFiles
          ? await backend.rewindConversation(conversationId, messageId, true)
          : null;
        if (!rewind) await backend.truncateConversation(conversationId, messageId);
        set((state) => {
          const messages = state.conversationMessages[conversationId] ?? [];
          const cut = messages.findIndex((message) => message.id === messageId);
          return { conversationMessages: { ...state.conversationMessages, [conversationId]: cut >= 0 ? messages.slice(0, cut) : messages }, activeRunId: null };
        });
        await get().sendMessage(content, attachments, files, refs, undefined, undefined, undefined, composer);
        return rewind;
      } catch (error) { set(errorPatch(error, '没能修改这条消息')); return null; }
    },
    rewindTo: async (messageId, files) => {
      const conversationId = get().activeConversationId;
      if (!conversationId || activeRunFor(conversationId)) return null;
      try {
        const result = await backend.rewindConversation(conversationId, messageId, files);
        if (get().activeConversationId === conversationId) set({ activeRunId: null });
        await reloadMessages(conversationId);
        return result;
      } catch (error) { set(errorPatch(error, '没能回退')); return null; }
    },
    redoRewind: async (conversationId, rewindId) => {
      try {
        await backend.redoRewind(conversationId, rewindId);
        await reloadMessages(conversationId);
        return true;
      } catch (error) { set(errorPatch(error, '没能重做')); return false; }
    },
    forkFrom: async (messageId, summarize = false) => {
      const source = get().activeConversationId;
      if (!source) return;
      try {
        const fork = await backend.forkConversation(source, messageId, summarize);
        const state = get();
        const parent = state.conversations.find((item) => item.id === source);
        const workspace = parent?.workspace;
        const conversationModels = { ...state.conversationModels, [fork.id]: state.conversationModels[source] ?? state.model };
        storageSet(CONVERSATION_MODELS, JSON.stringify(conversationModels));
        set((current) => ({
          conversations: [{ ...fork, workspace: fork.workspace ?? workspace }, ...current.conversations],
          conversationModels,
        }));
        await get().openConversation(fork);
      } catch (error) { set(errorPatch(error, '没能分叉')); }
    },
    setProfile: (profileId) => { storageSet(PROFILE, profileId); set({ profileId }); },
    reloadProfiles: async () => {
      const profiles = await backend.getProfiles().catch(() => get().profiles);
      set((state) => ({ profiles, profileId: profiles.some((profile) => profile.id === state.profileId) ? state.profileId : 'default' }));
    },
    setReasoningEffort: (reasoningEffort) => { storageSet(REASONING, reasoningEffort || null); set({ reasoningEffort }); },
    requestWorktree: (conversationId, baseBranch) => set((state) => {
      const { [conversationId]: _previous, ...rest } = state.worktreeRequests;
      return { worktreeRequests: baseBranch === null ? rest : { ...rest, [conversationId]: baseBranch ? { base_branch: baseBranch } : {} } };
    }),
    refreshConversations: async () => {
      try {
        const loaded = await backend.getConversations();
        set((state) => {
          // Keep a directory chosen in the UI until the backend has remembered it from a run.
          const conversations = loaded.map((item) => {
            const local = state.conversations.find((entry) => entry.id === item.id);
            return !item.workspace && local?.workspace ? { ...item, workspace: local.workspace } : item;
          });
          return { conversations, ...flags(conversations) };
        });
        window.dispatchEvent(new Event('atlas:session-status-activity'));
      } catch { /* keep the current list */ }
    },
    duplicateConversation: async (id) => {
      try {
        const copy = await backend.duplicateConversation(id);
        const state = get();
        const source = state.conversations.find((item) => item.id === id);
        const conversationModels = { ...state.conversationModels, [copy.id]: state.conversationModels[id] ?? state.model };
        storageSet(CONVERSATION_MODELS, JSON.stringify(conversationModels));
        set((current) => ({
          conversations: [{ ...copy, workspace: copy.workspace ?? source?.workspace }, ...current.conversations],
          conversationModels,
        }));
        await get().openConversation(copy);
      } catch (error) { set(errorPatch(error, '没能复制对话')); }
    },
    cancelSubtask: (runId, subtaskId) => { void backend.cancelSubtask(runId, subtaskId).catch((error) => set(errorPatch(error, '没能停止子任务'))); },
    steerSubtask: (runId, subtaskId, eventId, text) => {
      try { backend.steerSubtask(runId, subtaskId, text.trim(), eventId); return true; }
      catch (error) { set(errorPatch(error, '没能发送给子任务')); return false; }
    },
    saveRecipe: async (runId, name) => {
      try {
        const recipe = await backend.recipeFromRun(runId, name.trim());
        set((state) => ({ recipes: [recipe, ...state.recipes.filter((item) => item.id !== recipe.id)] }));
        return true;
      } catch (error) { set(errorPatch(error, '没能保存配方')); return false; }
    },
    deleteRecipe: async (id) => {
      try { await backend.deleteRecipe(id); set((state) => ({ recipes: state.recipes.filter((item) => item.id !== id) })); }
      catch (error) { set(errorPatch(error, '没能删除配方')); }
    },
    runRecipe: async (id, params) => {
      try {
        const rendered = await backend.renderRecipe(id, params);
        if (rendered.mode === 'plan') set({ nextRunMode: 'plan' });
        if (rendered.profile_id) get().setProfile(rendered.profile_id);
        for (const skill of rendered.active_skills ?? []) get().applySkill(skill);
        const conversationId = get().activeConversationId;
        if (rendered.workspace && conversationId) get().setWorkspace(conversationId, rendered.workspace);
        await get().sendMessage(rendered.prompt);
      } catch (error) { set(errorPatch(error, '配方没能运行')); }
    },
    reloadCommands: async (workspace) => {
      if (!get().connected) return;
      try {
        const commands = await backend.getCommands(workspace);
        set({ customCommands: commands });
      } catch { /* keep the previous list; the slash menu still works with built-ins */ }
    },
    compactConversation: async (id, note = '') => {
      const workspace = get().conversations.find((entry) => entry.id === id)?.workspace || '(no-workspace)';
      const commandId = crypto.randomUUID();
      recordPendingCommand({ commandId, workspace, kind: 'compression', summary: note || '压缩当前对话上下文', payload: { conversationId: id, content: `/compact ${note}`.trim() } });
      try {
        const result = await backend.compactConversation(id, note);
        settlePendingCommand(workspace, commandId);
        return result.before_tokens && result.after_tokens ? `上下文从约 ${result.before_tokens} 压到 ${result.after_tokens} tokens` : '已压缩上下文';
      } catch (error) { set(errorPatch(error, '压缩失败')); return null; }
    },

    // -- /init：AGENTS.md 提案 --------------------------------------------

    runInit: async () => {
      if (get().initBusy) return;
      const conversationId = get().activeConversationId;
      const workspace = get().conversations.find((item) => item.id === conversationId)?.workspace;
      if (typeof workspace !== 'string' || !workspace) { set({ error: '请先选择工作目录', errorDetail: null }); return; }
      set({ initOpen: true, initBusy: true, initError: null });
      try {
        const proposal = await backend.initPreview(workspace);
        set({ initProposal: proposal, initBusy: false });
      } catch (error) {
        set({ initBusy: false, initError: errorText(error, '没能生成 AGENTS.md 提案') });
      }
    },
    applyInit: async () => {
      const proposal = get().initProposal;
      if (!proposal || get().initApplying) return false;
      const conversationId = get().activeConversationId;
      const workspace = get().conversations.find((item) => item.id === conversationId)?.workspace ?? '';
      set({ initApplying: true, initError: null });
      try {
        // 后端冲突检测的接缝：文件已存在时必须原样回传预览读到的旧内容，不存在时必须是 null。
        await backend.initApply(workspace, proposal.proposed_content, proposal.exists ? proposal.existing_content : null);
        set({ initApplying: false, initOpen: false, initProposal: null, initError: null });
        return true;
      } catch (error) {
        set({ initApplying: false, initError: errorText(error, '写入失败') });
        return false;
      }
    },
    closeInit: () => set({ initOpen: false, initBusy: false, initApplying: false, initError: null, initProposal: null }),

    // -- C6R: 内部「打开文件」请求 ----------------------------------------

    requestFileOpen: (file, line = null, column = null) => {
      fileOpenNonce += 1;
      useAtlasStore.setState({ fileOpenRequest: { file, line: line ?? null, column: column ?? null, nonce: fileOpenNonce } });
    },
  };
});

/** Push pins and archives saved by older builds to the backend, then forget the local copy. */
async function migrateLegacyFlags(conversations: ConversationSummary[]): Promise<ConversationSummary[]> {
  const pinned = new Set(readList(LEGACY_PINNED));
  const archived = new Set(readList(LEGACY_ARCHIVED));
  if (!pinned.size && !archived.size) return conversations;
  const updated = await Promise.all(conversations.map(async (item) => {
    const patch = { ...(pinned.has(item.id) && !item.pinned ? { pinned: true } : {}), ...(archived.has(item.id) && !item.archived ? { archived: true } : {}) };
    if (!Object.keys(patch).length) return item;
    try { await backend.updateConversation(item.id, patch); return { ...item, ...patch }; } catch { return item; }
  }));
  storageSet(LEGACY_PINNED, null);
  storageSet(LEGACY_ARCHIVED, null);
  return updated;
}

function respondToApproval(eventId: string, choice: 'allow_once' | 'allow_always' | 'deny', reason?: string) {
  const { getState: get, setState: set } = useAtlasStore;
  const run = get().runs.find((item) => item.events.some((event) => event.id === eventId && event.type === 'approval.required'));
  if (!run) return;
  const workspace = get().conversations.find((item) => item.id === run.conversationId)?.workspace || '(no-workspace)';
  recordPendingCommand({ commandId: `approval:${run.id}:${eventId}`, workspace, kind: 'approval', summary: `Approval response: ${choice}` });
  try { backend.respondToApproval(run.id, { type: 'approval.response', event_id: eventId, choice, ...(reason?.trim() ? { reason: reason.trim() } : {}) }); }
  catch (error) { set(errorPatch(error, choice === 'deny' ? '拒绝请求失败' : '批准请求失败')); }
}

/** Fold a message into a running run. Returns false when it can't be delivered, so the caller can queue it. */
function steer(run: AgentRun, item: QueuedMessage, immediate = false): boolean {
  try { backend.steerRun(run.id, item.content, item.id, immediate); } catch { return false; }
  useAtlasStore.setState((state) => ({ pendingSteers: { ...state.pendingSteers, [run.id]: [...(state.pendingSteers[run.id] ?? []), item] } }));
  return true;
}

async function startRun(conversationId: string, item: QueuedMessage) {
  const { getState: get, setState: set } = useAtlasStore;
  const { content, attachments, files } = item;
  let conversation = get().conversations.find((entry) => entry.id === conversationId);
  // 旧版本建过英文占位标题，一并视为「还没命名」。
  if (conversation?.title === '新对话' || conversation?.title === 'New conversation') {
    const title = content.slice(0, 40) || '新对话';
    try {
      await backend.renameConversation(conversation.id, title);
      set((state) => ({ conversations: state.conversations.map((entry) => entry.id === conversationId ? { ...entry, title } : entry) }));
      conversation = { ...conversation, title };
    } catch (error) {
      set(errorPatch(error, '无法更新对话标题'));
    }
  }
  const mode = item.runMode ?? get().nextRunMode;
  const cacheBypassKey = 'atlas.preference.cache-bypass-next-conversation';
  const bypassPromptCache = storageGet(cacheBypassKey) === conversationId;
  if (bypassPromptCache) storageSet(cacheBypassKey, null);
  const overrides = get().pendingRunOverrides;
  const run = get().createRun(conversationId, conversation?.title ?? content.slice(0, 80));
  const interrupted = [...get().runs].reverse().find((candidate) =>
    candidate.conversationId === conversationId && candidate.status === 'failed',
  );
  // 媒体回显只保留小图 / 内容寻址引用：同步先挂上可立即显示的媒体，大 data URL 稍后换算成引用替换。
  const initialMedia = initialPromptMedia(attachments, files, item.media);
  set((current) => ({ runPrompts: capRunPrompts({ ...current.runPrompts, [run.id]: slimPrompt({ content, attachments, files, media: initialMedia, refs: item.refs, ...(item.agentId ? { agentId: item.agentId } : {}) }) }, run.id), nextRunMode: 'act', pendingRunOverrides: null }));
  if (attachments.length || files.length) {
    void buildPromptMedia(attachments, files, item.media).then((media) => {
      const existing = get().runPrompts[run.id];
      if (!existing || samePromptMedia(existing.media, media)) return;
      set((state) => {
        const prompt = state.runPrompts[run.id];
        return prompt ? { runPrompts: { ...state.runPrompts, [run.id]: { ...prompt, media } } } : {};
      });
    }).catch(() => undefined);
  }
  // 流式 delta 按 ~12.5Hz 合并进 store；其余事件先冲出攒着的 delta 再立即透传，顺序不变。
  const buffer = createEventBuffer((events) => { for (const event of events) get().appendEvent(event); });
  const handleEvent = (envelope: RuntimeEventEnvelope) => {
    // The server answers a malformed outbound frame with `protocol.error`, which
    // is not an agent_event. Surfacing it is the whole point of validating: a
    // silent drop would look identical to the message never arriving.
    const protocolError = envelope as unknown as { type?: string; error?: unknown };
    if (protocolError?.type === 'protocol.error') {
      const detail = typeof protocolError.error === 'string' ? protocolError.error : '未知协议错误';
      set({ error: `发送失败：${detail}`, errorDetail: detail });
      return;
    }
    if (!isRuntimeEvent(envelope)) return;
    const event = normalizeRuntimeEvent(envelope);
    if (event?.type === 'approval.responded') {
      const data = event.data as { event_id?: unknown } | undefined;
      if (typeof data?.event_id === 'string') settlePendingCommand(workspace ?? '(no-workspace)', `approval:${run.id}:${data.event_id}`);
    }
    if (event?.type === 'run.usage') {
      const data = event.data as { atlas_cache_debug?: unknown } | undefined;
      if (data?.atlas_cache_debug && typeof data.atlas_cache_debug === 'object') {
        try { localStorage.setItem(`atlas.cache-debug.${conversationId}`, JSON.stringify(data.atlas_cache_debug)); } catch { /* diagnostics are best effort */ }
      }
    }
    if (event) buffer.push(event);
  };
  const workspace = typeof conversation?.workspace === 'string' && conversation.workspace ? conversation.workspace : undefined;
  const state = get();
  const worktree = state.worktreeRequests[conversationId];
  const targetModelId = overrides?.model ?? item.model ?? state.conversationModels[run.conversationId] ?? state.model;
  const supportsEffort = Boolean(state.models.find((model) => model.id === targetModelId)?.supports_reasoning_effort);
  const envByConversationKey = 'atlas.preference.session-env-by-conversation';
  let envByConversation: Record<string, Record<string, string>> = {};
  try {
    const parsed = JSON.parse(storageGet(envByConversationKey) ?? '{}') as unknown;
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) envByConversation = parsed as Record<string, Record<string, string>>;
  } catch { /* invalid local preset cache is ignored */ }
  const nextEnv = storageGet('atlas.preference.session-env-next');
  if (nextEnv) {
    try {
      const parsed = JSON.parse(nextEnv) as unknown;
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)
          && Object.values(parsed).every((value) => typeof value === 'string')) {
        envByConversation[conversationId] = parsed as Record<string, string>;
        storageSet(envByConversationKey, JSON.stringify(envByConversation));
      }
    } catch { /* malformed preset data is dropped */ }
    storageSet('atlas.preference.session-env-next', null);
  }
  if (worktree) useAtlasStore.getState().requestWorktree(conversationId, null);
  // agent_id rides along for persistent-agent runs (integration-map §5: WS run.start
  // gains an optional agent_id/group_id). The adapter's RunStartRequest type predates
  // W1, so the extra field is attached via an assertion at this one call site.
  const request = {
    type: 'run.start', run_id: run.id, content, conversation_id: run.conversationId, model: targetModelId, attachments, active_skills: state.activeSkills,
    ...(storageGet('atlas.preference.daybreak') === 'true' ? { daybreak: true } : {}),
    ...(bypassPromptCache ? { bypass_prompt_cache: true } : {}),
    ...(item.messageSkills?.length ? { message_skills: item.messageSkills } : {}),
    ...(files.length ? { files } : {}), ...(mode === 'plan' ? { mode } : {}), ...(workspace ? { workspace } : {}),
    ...((item.profileId ?? state.profileId) !== 'default' ? { profile_id: item.profileId ?? state.profileId } : {}),
    ...(item.agentId ? { agent_id: item.agentId } : {}),
    ...(interrupted ? { resume_from: interrupted.id } : {}),
    ...((item.reasoningEffort ?? state.reasoningEffort) && supportsEffort ? { reasoning_effort: item.reasoningEffort ?? state.reasoningEffort } : {}),
    ...(envByConversation[conversationId] ? { session_env: envByConversation[conversationId] } : {}),
    ...(worktree && !conversation?.worktree_path ? { worktree } : {}),
    ...(overrides?.tool_allow ? { tool_allow: overrides.tool_allow } : {}),
    ...(overrides?.tool_deny?.length ? { tool_deny: overrides.tool_deny } : {}),
    // Always explicit: the backend falls back to the conversation's saved settings when a field is missing.
    permission_mode: item.permissionMode ?? conversation?.permission_mode ?? 'full_access',
    executor: conversation?.executor || 'atlas',
    sandbox: conversation?.sandbox ?? null,
    allowed_paths: conversation?.allowed_paths ?? [],
    extra_roots: conversation?.extra_roots ?? [],
    ...(item.refs?.files.length ? { context_files: item.refs.files } : {}),
    ...(item.refs?.conversations.length ? { context_conversations: item.refs.conversations } : {}),
    ...(item.refs?.quotes?.length ? { quoted_message_ids: item.refs.quotes } : {}),
    ...(item.composerText !== undefined ? { composer_text: item.composerText } : {}),
    ...(item.composerMentions?.length ? { composer_mentions: item.composerMentions } : {}),
  } as Parameters<typeof backend.startRun>[0];
  const ledgerWorkspace = workspace ?? '(no-workspace)';
  recordPendingCommand({ commandId: item.id, workspace: ledgerWorkspace, kind: 'input', summary: content, payload: { conversationId, content, refs: item.refs ?? null, attachments: attachments.map((name) => ({ name })) } });
  void backend.startRun(request, handleEvent, () => get().getRun(run.id)?.status === 'paused')
    .then(() => settlePendingCommand(ledgerWorkspace, item.id))
    .catch((error) => {
      set({ mode: backend.mode, connected: backend.mode === 'backend', ...errorPatch(error, '运行启动失败') });
      if (item.dispatched) set((state) => {
        const pending = state.queue[conversationId] ?? [];
        const restored = { ...item, dispatched: false };
        return { queue: { ...state.queue, [conversationId]: pending.some((entry) => entry.id === item.id) ? pending.map((entry) => entry.id === item.id ? restored : entry) : [restored, ...pending] }, queuePaused: { ...state.queuePaused, [conversationId]: true }, queuePauseReason: { ...state.queuePauseReason, [conversationId]: 'error' } };
      });
      const current = get().getRun(run.id);
      if (current && !terminal.has(current.status)) get().appendEvent({ id: `${run.id}:transport-failure`, runId: run.id, sequence: current.lastEventSequence + 1, type: 'run.failed', timestamp: new Date().toISOString(), data: { detail: errorText(error, t("运行启动失败")) } });
    })
    .finally(() => buffer.dispose());
}

const reattaching = new Set<string>();

/**
 * After a reload the renderer forgets runs that are still alive on the backend (for example one
 * waiting for a question-card answer), so the card would vanish and the run would wait forever.
 * Ask the backend which runs of this conversation are still running/waiting and replay them.
 */
async function reattachActiveRun(conversationId: string) {
  const { getState: get, setState: set } = useAtlasStore;
  if (reattaching.has(conversationId) || activeRunFor(conversationId)) return;
  reattaching.add(conversationId);
  try {
    const items = await backend.liveBackendRuns().catch(() => []);
    for (const item of items.filter((entry) => entry.conversation_id === conversationId)) {
      if (get().getRun(item.run_id)) continue;
      const conversation = get().conversations.find((entry) => entry.id === conversationId);
      const timestamp = new Date().toISOString();
      const run: AgentRun = { id: item.run_id, conversationId, title: conversation?.title ?? t("运行中的任务"), status: 'running', phase: 'execution', startedAt: timestamp, updatedAt: timestamp, lastEventSequence: 0, events: [], background: get().activeConversationId !== conversationId };
      set((state) => state.activeConversationId === conversationId
        ? { runs: pruneRuns([...state.runs, run], run.id), activeRunId: run.id, busy: true }
        : { runs: pruneRuns([...state.runs, run], state.activeRunId), busy: true });
      const buffer = createEventBuffer((events) => { for (const event of events) get().appendEvent(event); });
      const handleEvent = (envelope: RuntimeEventEnvelope) => {
        // attachRun now forwards protocol.error frames; surface them like a fresh run does
        // instead of dropping them at the isRuntimeEvent check.
        const protocolError = envelope as unknown as { type?: string; error?: unknown };
        if (protocolError?.type === 'protocol.error') {
          const detail = typeof protocolError.error === 'string' ? protocolError.error : '未知协议错误';
          set({ error: `发送失败：${detail}`, errorDetail: detail });
          return;
        }
        if (!isRuntimeEvent(envelope)) return;
        const event = normalizeRuntimeEvent(envelope);
        if (event?.type === 'approval.responded') {
          const data = event.data as { event_id?: unknown } | undefined;
          if (typeof data?.event_id === 'string') {
            const workspace = get().conversations.find((entry) => entry.id === conversationId)?.workspace || '(no-workspace)';
            settlePendingCommand(workspace, `approval:${item.run_id}:${data.event_id}`);
          }
        }
        if (event) buffer.push(event);
      };
      void backend.attachRun(item.run_id, handleEvent).catch((error: unknown) => {
        // A rejected follow must not leave the run pinned as busy forever: mark it failed
        // (unless it already finished) and recompute every derived busy/paused field, even
        // for a background run whose activeRunId belongs to another conversation.
        set((state) => runAttachFailureState(state, item.run_id, errorPatch(error, t("恢复运行中的任务失败"))));
      }).finally(() => buffer.dispose());
    }
  } finally {
    reattaching.delete(conversationId);
  }
}

function activeRunFor(conversationId: string): AgentRun | undefined {
  return useAtlasStore.getState().runs.find((run) => run.conversationId === conversationId && !terminal.has(run.status));
}

/** Start the next queued message once the conversation is idle, unless its queue was paused by Stop. */
async function dispatchQueue(conversationId: string) {
  const { getState: get, setState: set } = useAtlasStore;
  const [next, ...rest] = get().queue[conversationId] ?? [];
  if (!next || queueDispatching.has(conversationId) || get().queuePaused[conversationId] || get().queueEditLocks[conversationId] || activeRunFor(conversationId)) return;
  queueDispatching.add(conversationId);
  set((state) => ({ queue: { ...state.queue, [conversationId]: [{ ...next, dispatched: true }, ...rest] } }));
  try {
    const starting = startRun(conversationId, { ...next, dispatched: true });
    set((state) => ({ queue: { ...state.queue, [conversationId]: (state.queue[conversationId] ?? []).filter((item) => item.id !== next.id) } }));
    await starting;
  } finally { queueDispatching.delete(conversationId); }
}

function download(filename: string, text: string, type: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// -- MCP App / plugin UI write-back bridge --------------------------------
// Plugin pages and MCP Apps dispatch DOM events instead of calling store
// actions directly, so the iframe component and the store stay decoupled.
// The iframe validates the postMessage boundary; these listeners re-check the
// payload shape and size because any same-document script can dispatch a
// CustomEvent with the same name.

export const MCP_APP_MESSAGE_EVENT = 'atlas:mcp-app:ui/message';
export const MCP_APP_CONTEXT_EVENT = 'atlas:mcp-app:ui/update-model-context';
/** Mirrors the iframe bridge cap; one host event may carry at most 32 KiB of text. */
export const MCP_APP_MAX_TEXT_BYTES = 32 * 1024;

let disposeMcpAppBridge: (() => void) | null = null;

function bridgeText(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text) return null;
  try {
    if (new TextEncoder().encode(text).length > MCP_APP_MAX_TEXT_BYTES) return null;
  } catch {
    if (text.length > MCP_APP_MAX_TEXT_BYTES) return null;
  }
  return text;
}

/** MCP Apps send `content: ContentBlock[]`; plugin pages send a flat `text`. */
function bridgeContentText(value: unknown): string | null {
  if (typeof value === 'string') return bridgeText(value);
  if (!Array.isArray(value)) return null;
  const parts = value.flatMap((part) => (
    part && typeof part === 'object' && (part as { type?: unknown }).type === 'text'
      && typeof (part as { text?: unknown }).text === 'string'
      ? [(part as { text: string }).text]
      : []
  ));
  return parts.length ? bridgeText(parts.join('\n')) : null;
}

function bridgeDetailText(detail: Record<string, unknown> | undefined): string | null {
  if (!detail) return null;
  return bridgeText(detail.text) ?? bridgeContentText(detail.content) ?? bridgeContentText(detail.message);
}

function bridgeLabel(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim().slice(0, 200) : undefined;
}

/**
 * Install the store side of the plugin page / MCP App bridge. Idempotent: the
 * second call returns the existing disposer instead of stacking listeners.
 * In a renderer this runs automatically at module load; tests can call the
 * returned disposer and install again.
 */
export function installMcpAppBridge(): () => void {
  if (typeof window === 'undefined') return () => undefined;
  if (disposeMcpAppBridge) return disposeMcpAppBridge;

  const onMessage = (event: Event) => {
    const detail = (event as CustomEvent<Record<string, unknown> | undefined>).detail;
    const text = bridgeDetailText(detail);
    if (!text) return;
    // ZCode semantics: a page's sendMessage() is the user acting in the page;
    // the panel shows the message source next to the iframe.
    Promise.resolve(useAtlasStore.getState().sendMessage(text))
      .catch((error: unknown) => useAtlasStore.setState(errorPatch(error, '插件页面消息发送失败')));
  };

  const onContext = (event: Event) => {
    const detail = (event as CustomEvent<Record<string, unknown> | undefined>).detail;
    const text = bridgeDetailText(detail);
    if (!text) return;
    const plugin = bridgeLabel(detail?.plugin);
    const surface = bridgeLabel(detail?.surface);
    // The Composer/MessageThread are owned by another change; until they read
    // this field it is held here (latest update wins) and surfaced in reports.
    useAtlasStore.setState({
      pendingPluginContext: {
        text,
        ...(plugin ? { plugin } : {}),
        ...(surface ? { surface } : {}),
        receivedAt: Date.now(),
      },
    });
  };

  window.addEventListener(MCP_APP_MESSAGE_EVENT, onMessage);
  window.addEventListener(MCP_APP_CONTEXT_EVENT, onContext);
  disposeMcpAppBridge = () => {
    window.removeEventListener(MCP_APP_MESSAGE_EVENT, onMessage);
    window.removeEventListener(MCP_APP_CONTEXT_EVENT, onContext);
    disposeMcpAppBridge = null;
  };
  return disposeMcpAppBridge;
}

if (typeof window !== 'undefined') installMcpAppBridge();
