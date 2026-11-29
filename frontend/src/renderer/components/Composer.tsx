import { localizeTable, t, readLocale } from '../services/i18n';
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react';
import { Accessibility, ArrowLeft, ArrowRight, ArrowUp, AtSign, Camera, ChevronDown, ChevronRight, CircleHelp, Code2, Ellipsis, ExternalLink, File as FileIcon, Film, Hash, ImagePlus, Image as ImageIcon, Keyboard, MessageCircle, Mic, Paperclip, Quote, Repeat, Search, Sparkles, RotateCcw, Save, Trash2, X, type LucideIcon } from 'lucide-react';
import type { ModelInfo, ReasoningEffort } from '@atlas/backend-adapter';
import { fuzzyScore } from '../services/fuzzy';
import { hasFileDropPayload, readDroppedItems } from '../services/fileDrop';
import { matchSlashCommands, registerSlashCommands, resolveSlashAvailability, type SlashCommand } from '../services/slashCommands';
import { detectComposerTrigger, LatestComposerLookup } from './composerInput';
import ModelEffortMenu from './composerInput/ModelEffortMenu';
import { resolveMessageSkillReferences } from './skillMentions';
import { planShortcutArgument } from '../services/planShortcut';
import { cn } from '../ui/cn';
import { isImeComposing, isSubmitEnter } from '../ui/inputModality';
import { ESCAPE_PRIORITY, isTopEscapeLayer, registerEscapeHandler } from '../ui/escapeLayers';
import { publishDesktopPreference, subscribeDesktopPreferences } from '../desktop-surface';
import { ContextUsageControl } from './TokenUsage';
import type { UsageSummary } from './runInsights';
import { Dialog } from '../ui/Dialog';
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from '../ui/Menu';
import { Tip } from '../ui/Tooltip';
import WhiteboardLauncher from './whiteboard/WhiteboardLauncher';
import { ExpertModeToggle, useExpertMode } from './settings/ExpertModePanel';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import { api } from '../services/api';

import { applyVimOperator, lineBounds, moveVimCursor } from '../services/vimEditor';
import type { AttachmentItemState } from '../services/attachmentQueue';
import type { CaptureWindowOption, RecentScreenshot } from '../../shared/ipc';

type Intent = { label: string; icon: LucideIcon; note?: string };

const INTENTS: Array<[RegExp, Intent]> = localizeTable([
  [/视频|短片|剪辑|动画|video/i, { label: t("视频"), icon: Film, note: '视频生成还没接入，会先按对话处理' }],
  [/画|生图|图片|插画|海报|头像|logo|配图|image/i, { label: t("生图"), icon: ImageIcon, note: '想直接出图，可以切到「图像」' }],
  [/每天|每周|每月|定时|提醒我|每隔|自动(执行|运行)|cron/i, { label: t("自动化"), icon: Repeat, note: '也可以在「自动化」里建成定时任务' }],
  [/代码|bug|报错|函数|接口|重构|编译|测试用例|仓库|git|python|typescript|javascript|sql|\.tsx?\b|\.py\b/i, { label: t("代码"), icon: Code2 }],
  [/搜索|调研|查一下|资料|对比|最新|新闻|research/i, { label: t("调研"), icon: Search }],
]);

export function guessIntent(text: string): Intent | null {
  if (text.trim().length < 2) return null;
  return INTENTS.find(([pattern]) => pattern.test(text))?.[1] ?? { label: t("日常"), icon: MessageCircle };
}

/** Something an @ or # mention can refer to. */
export interface MentionItem { kind: 'file' | 'conversation' | 'resource' | 'element' | 'quote'; id: string; label: string; hint?: string; group?: string; groupLabel?: string; groupCurrent?: boolean }

/** A toolbar control that can move into the overflow menu as the composer narrows. */
export interface ComposerToolItem {
  id: string;
  /** Larger numbers stay in the row longer. */
  priority: number;
  node: ReactNode;
  /** Controls such as permissions stay visible even below the measured budget. */
  pinned?: boolean;
  label?: string;
}

const TOOL_GAP = 6;
const TOOL_OVERFLOW_WIDTH = 30;

/**
 * Decide which toolbar items remain inline for a measured width. Pure so the
 * width breakpoints can be tested without a browser layout engine.
 */
export function fitComposerToolIds(
  availableWidth: number,
  widths: Readonly<Record<string, number>>,
  items: readonly ComposerToolItem[],
  options: { gap?: number; overflowWidth?: number } = {},
): { visible: string[]; hidden: string[] } {
  const gap = options.gap ?? TOOL_GAP;
  const total = items.reduce((sum, item, index) => sum + (widths[item.id] ?? 0) + (index ? gap : 0), 0);
  let budget = availableWidth;
  if (total > availableWidth && items.length) budget -= options.overflowWidth ?? TOOL_OVERFLOW_WIDTH;
  const chosen = new Set<ComposerToolItem>();
  let used = 0;
  const take = (item: ComposerToolItem) => {
    const width = widths[item.id] ?? 0;
    const extra = chosen.size ? gap : 0;
    if (used + extra + width <= budget) { chosen.add(item); used += extra + width; return true; }
    return false;
  };
  // Pinned controls are contracted to stay visible even when the row cannot fit them.
  for (const item of items) if (item.pinned) { chosen.add(item); used += (chosen.size > 1 ? gap : 0) + (widths[item.id] ?? 0); }
  const ranked = items
    .map((item, index) => ({ item, index }))
    .filter(({ item }) => !item.pinned)
    .sort((left, right) => right.item.priority - left.item.priority || left.index - right.index);
  for (const { item } of ranked) take(item);
  return {
    visible: items.filter((item) => chosen.has(item)).map((item) => item.id),
    hidden: items.filter((item) => !chosen.has(item)).map((item) => item.id),
  };
}

/** The @, #, or $ query being typed at the end of the draft, if any. */
export function mentionAt(value: string): { trigger: '@' | '#' | '$'; query: string; start: number } | null {
  const hit = composerMentionAt(value, value.length);
  return hit && { trigger: hit.trigger, query: hit.query, start: hit.start };
}

function composerMentionAt(value: string, caret: number, composing = false) {
  const before = value.slice(0, caret);
  const line = before.slice(before.lastIndexOf('\n') + 1);
  if (/^\s*#(?:\s+|记住(?=[:：\s]|$))/.test(line)) return null;
  const hit = detectComposerTrigger(value, caret, composing);
  return hit && hit.trigger !== '/' ? { ...hit, trigger: hit.trigger } : null;
}

/**
 * Real `@file` completion source backed by the workspace endpoints.
 *
 * `GET /api/workspace/search` (exposed as `backend.searchWorkspace`) ranks git-tracked
 * files by name for a non-empty query. For a bare `@` there is no query to rank, so
 * the top level of `GET /api/workspace/tree` is used to offer the first files in the
 * working directory. Both endpoints already exist on the backend; nothing is faked
 * or hard-coded here. Errors degrade to an empty list so the popup simply stays shut.
 */
export async function findWorkspaceFileMentions(root: string, query: string, limit = 8, signal?: AbortSignal): Promise<MentionItem[]> {
  const workspaceRoot = root.trim();
  if (!workspaceRoot) return [];
  const taken = new Set<string>();
  const toItem = (path: string, name: string): MentionItem | null => {
    if (!path || taken.has(path)) return null;
    taken.add(path);
    return { kind: 'file', id: path, label: name || path.split(/[\\/]/).pop() || path, hint: path };
  };
  try {
    if (query.trim()) {
      const hits = await backend.searchWorkspace(workspaceRoot, query, limit, signal);
      return hits.filter((hit) => hit.type === 'file').map((hit) => toItem(hit.path, hit.name)).filter((item): item is MentionItem => item !== null).slice(0, limit);
    }
    const params = new URLSearchParams({ root: workspaceRoot, path: '' });
    const tree = await api<{ entries?: Array<{ name?: string; path?: string; type?: string }> }>(
      backend.apiBaseUrl, `/api/workspace/tree?${params.toString()}`, { signal },
    );
    return (tree.entries ?? [])
      .filter((entry) => entry.type === 'file')
      .map((entry) => toItem(String(entry.path ?? ''), String(entry.name ?? '')))
      .filter((item): item is MentionItem => item !== null)
      .slice(0, limit);
  } catch {
    return [];
  }
}

/** The working directory the composer should search when no `findMentions` host is wired. */
export function composerWorkspaceRoot(state: ReturnType<typeof useAtlasStore.getState>): string {
  const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
  return conversation?.worktree_path || conversation?.workspace || state.draftWorkspace || '';
}

/** Pastes longer than this (a log, a whole file) become an attachment. */
const LONG_PASTE = 4000;
const SCREEN_READER_MODE_KEY = 'atlas.composer.screen-reader-mode';
const ENTER_TO_SEND_KEY = 'atlas.preference.enter-to-send';
export function applyRewrittenDraft(current: string, rewritten: string, append: boolean): string {
  const content = rewritten.trim();
  return append && current.trim() ? `${current.trim()}\n\n${content}` : content;
}
function readScreenReaderMode(): boolean {
  try { return localStorage.getItem(SCREEN_READER_MODE_KEY) === 'true'; } catch { return false; }
}
function readEnterToSend(): boolean {
  try { return localStorage.getItem(ENTER_TO_SEND_KEY) !== 'false'; } catch { return true; }
}
function readShortcutHints(): boolean {
  // Opt-in only: the full shortcut legend stays out of the way until the user turns it on.
  try { return localStorage.getItem('atlas.shortcut-hints') === 'true'; } catch { return false; }
}

export interface ComposerMode { id: string; label: string; icon: LucideIcon }

/** An entry in the `/` menu. `takesArgument` commands receive the text typed after the command name. */
export type { SlashCommand } from '../services/slashCommands';

interface SkillSuggestion {
  id: string;
  skillName: string;
  label: string;
  hint?: string;
  group: string;
  source: string;
}

export type ComposerSuggestion = SlashCommand | MentionItem | SkillSuggestion;
export type SuggestionRow = { type: 'group'; key: string; group: string; label: string; current: boolean; count: number; collapsed: boolean }
  | { type: 'item'; key: string; item: ComposerSuggestion; index: number };

/** Turn grouped mention candidates into render rows; collapsed groups keep only their header. */
export function buildSuggestionRows(suggestionCandidates: readonly ComposerSuggestion[], collapsedGroups: Readonly<Record<string, boolean>>): SuggestionRow[] {
  const rows: SuggestionRow[] = [];
  let previousGroup: string | undefined;
  let itemIndex = 0;
  for (const item of suggestionCandidates) {
    const grouped = 'kind' in item && item.group ? item : null;
    if (grouped?.group) {
      if (grouped.group !== previousGroup) {
        rows.push({
          type: 'group', key: `group:${grouped.group}`, group: grouped.group,
          label: grouped.groupLabel ?? grouped.group,
          current: Boolean(grouped.groupCurrent),
          count: suggestionCandidates.filter((entry) => 'kind' in entry && entry.group === grouped.group).length,
          collapsed: Boolean(collapsedGroups[grouped.group]),
        });
        previousGroup = grouped.group;
      }
      if (!collapsedGroups[grouped.group]) rows.push({ type: 'item', key: item.id, item, index: itemIndex++ });
    } else {
      previousGroup = undefined;
      rows.push({ type: 'item', key: item.id, item, index: itemIndex++ });
    }
  }
  return rows;
}

/** Commands matching a `/query` draft; only while the draft is a single command word (plus an argument for argument commands). */
export function matchCommands(value: string, commands: SlashCommand[]): SlashCommand[] {
  return matchSlashCommands(value, commands);
}

export function matchSkillSuggestions(query: string, commands: readonly SlashCommand[]): SkillSuggestion[] {
  return commands
    .filter((command) => command.id.startsWith('skill-'))
    .map((command, index) => {
      const skillName = command.label.replace(/^\/+/, '');
      return {
        command,
        index,
        skillName,
        score: query ? fuzzyScore(query, skillName) : 0,
      };
    })
    .filter((item) => item.score >= 0)
    .sort((left, right) => right.score - left.score || left.index - right.index)
    .slice(0, 8)
    .map(({ command, skillName }) => ({
      id: command.id,
      skillName,
      label: `$${skillName}`,
      hint: command.hint,
      group: '本轮技能调用预览',
      source: command.source ?? '技能',
    }));
}

export function selectedSkillCalls(value: string, commands: readonly SlashCommand[]): Array<{
  name: string; description: string; source: string;
}> {
  const skills = commands.filter((command) => command.id.startsWith('skill-'));
  const names = resolveMessageSkillReferences(value, skills.map((command) => command.label.replace(/^\/+/, '')));
  return names.map((name) => {
    const command = skills.find((item) => item.label.replace(/^\/+/, '').toLocaleLowerCase() === name.toLocaleLowerCase());
    return { name, description: command?.hint || t("该技能没有提供说明。"), source: command?.source || '技能' };
  });
}

/** 已发送消息的召回历史；默认按工作区隔离，可通过偏好切回全局历史。 */
const HISTORY_KEY = 'atlas.composer-history';
const SLASH_HISTORY_KEY = 'atlas.slash-command-history';
const HISTORY_LIMIT = 50;
const historyKey = (base: string, workspace: string) => workspace ? `${base}.workspace.${encodeURIComponent(workspace.trim())}` : base;
function useGlobalHistory(): boolean {
  try { return localStorage.getItem('atlas.composer-history-scope') === 'global'; } catch { return false; }
}
function readHistory(workspace = ''): string[] {
  try {
    const scoped = historyKey(HISTORY_KEY, workspace);
    const saved = localStorage.getItem(scoped);
    const parsed: unknown = JSON.parse(saved ?? (workspace && !useGlobalHistory() ? '[]' : localStorage.getItem(HISTORY_KEY) ?? '[]'));
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string' && item.trim().length > 0).slice(-HISTORY_LIMIT) : [];
  } catch { return []; }
}
function appendHistory(text: string, workspace = ''): string[] {
  const trimmed = text.trim();
  if (!trimmed) return readHistory(workspace);
  const key = useGlobalHistory() ? HISTORY_KEY : historyKey(HISTORY_KEY, workspace);
  const next = [...readHistory(workspace).filter((item) => item !== trimmed), trimmed].slice(-HISTORY_LIMIT);
  try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* storage unavailable */ }
  return next;
}
function readSlashHistory(workspace = ''): string[] {
  try {
    const scoped = historyKey(SLASH_HISTORY_KEY, workspace);
    const saved = localStorage.getItem(scoped);
    const parsed: unknown = JSON.parse(saved ?? (workspace && !useGlobalHistory() ? '[]' : localStorage.getItem(SLASH_HISTORY_KEY) ?? '[]'));
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string' && item.startsWith('/') && item.trim().length > 1).slice(-HISTORY_LIMIT) : [];
  } catch { return []; }
}
function appendSlashHistory(text: string, workspace = ''): string[] {
  const value = text.trim();
  if (!value.startsWith('/') || value.length < 2) return readSlashHistory(workspace);
  const key = useGlobalHistory() ? SLASH_HISTORY_KEY : historyKey(SLASH_HISTORY_KEY, workspace);
  const next = [...readSlashHistory(workspace).filter((item) => item !== value), value].slice(-HISTORY_LIMIT);
  try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* storage unavailable */ }
  return next;
}
function commandFrequency(history: readonly string[]): Record<string, number> {
  return history.reduce<Record<string, number>>((counts, item) => {
    const id = item.trim().split(/\s+/, 1)[0]?.slice(1).toLowerCase();
    if (id) counts[id] = (counts[id] ?? 0) + 1;
    return counts;
  }, {});
}

interface ComposerProps {
  value: string;
  onChange: (value: string) => void;
  /** Live caret/selection in the textarea, used by voice insertion to land at the right place. */
  onSelectionChange?: (start: number, end: number) => void;
  onSubmit: () => void;
  placeholder: string;
  attachments: string[];
  onRemoveAttachment: (index: number) => void;
  onPickImages: (files: FileList | File[] | null) => void;
  onPickFolders?: (folders: Array<{ name: string; path: string; count: number }>) => void;
  listening: boolean;
  onToggleMic: () => void;
  speechInputMode?: 'toggle' | 'hold';
  onStartMic?: () => void;
  onStopMic?: () => void;
  models: ModelInfo[];
  model: string;
  onSelectModel: (id: string) => void;
  onManageModels: () => void;
  /**
   * Thinking level for the merged model + effort menu. Omit the trio to keep the
   * menu model-only, so existing callers need no change.
   */
  reasoningEffort?: ReasoningEffort | '';
  onSelectReasoningEffort?: (effort: ReasoningEffort | '') => void;
  /** Host allow-list of levels; absent = derive from the current model's `reasoning_efforts`. */
  reasoningEfforts?: readonly ReasoningEffort[];
  /** Plugin page context waiting to be attached to the next message. */
  pluginContext?: { text: string; plugin?: string; surface?: string } | null;
  onClearPluginContext?: () => void;
  status: string;
  autoFocus?: boolean;
  /** `hero` is the large home composer; `dock` sits under a conversation. */
  variant?: 'hero' | 'dock';
  modes?: { value: string; options: ComposerMode[]; onChange: (id: string) => void };
  onCyclePermission?: () => void;
  /** Content shown above the text area, e.g. the live run status. */
  header?: ReactNode;
  commands?: SlashCommand[];
  commandAvailability?: { hasConversation: boolean; busy: boolean };
  /** Non-image attachments, shown as chips. */
  files?: Array<{ name: string; size: number }>;
  onRemoveFile?: (index: number) => void;
  /** Looks up @ files / # conversations for the query being typed. */
  findMentions?: (trigger: '@' | '#', query: string, signal?: AbortSignal) => Promise<MentionItem[]>;
  /** Working directory used by the built-in `@file` source when `findMentions` is not supplied. */
  workspaceRoot?: string;
  /** Picked mentions, shown as chips and sent as context. */
  mentions?: MentionItem[];
  onAddMention?: (item: MentionItem) => void;
  onRemoveMention?: (item: MentionItem) => void;
  /** Called instead of inserting pasted text longer than LONG_PASTE characters. */
  onLongPaste?: (text: string) => void;
  onExternalEditor?: () => void;
  attachmentProgress?: string;
  /** Per-file states for large batches; when present the status row renders one line per item. */
  attachmentItems?: ComposerAttachmentItemStatus[];
  failedAttachmentCount?: number;
  onRetryFailedAttachments?: () => void;
  onCancelAttachmentUpload?: () => void;
  failedAttachments?: Array<{ id: string; name: string }>;
  onRetryAttachment?: (id: string) => void;
  onCancelAttachment?: (id: string) => void;
  onRetryAttachmentItem?: (id: string) => void;
  onCancelAttachmentItem?: (id: string) => void;
  /** Extra toolbar controls next to the attach button (working directory, plan mode). */
  tools?: ReactNode;
  /** Structured toolbar controls, ordered into an overflow menu by measured width. */
  toolItems?: ComposerToolItem[];
  onEnhancePrompt?: (text: string) => Promise<string>;
  onRefineLastAnswer?: () => Promise<string>;
  onAttachDrawing?: (dataUrl: string) => boolean;
  contextKey?: string;
  contextUsage?: UsageSummary['context'];
  contextFiles?: string[];
  onListCaptureWindows?: () => Promise<CaptureWindowOption[]>;
  onCaptureWindow?: (sourceId: string) => Promise<void>;
  recentScreenshots?: RecentScreenshot[];
  onPickRecentScreenshot?: (screenshot: RecentScreenshot) => void;
  onPickRecentScreenshots?: (screenshots: RecentScreenshot[]) => void;
  onDeleteRecentScreenshot?: (id: string) => void;
}

export interface ComposerAttachmentItemStatus {
  id: string;
  name: string;
  state: AttachmentItemState;
  loaded?: number;
  total?: number;
  error?: string;
}

const ATTACHMENT_STATE_LABEL: Record<AttachmentItemState, string> = {
  waiting: '等待',
  reading: '读取',
  uploading: '上传',
  submitting: '提交',
  done: '完成',
  error: '失败',
};

export function ComposerAttachmentStatus({ progress, items = [], failedCount = 0, failedAttachments = [], onCancel, onRetry, onRetryAttachment, onCancelAttachment, onRetryItem, onCancelItem }: {
  progress?: string;
  items?: ComposerAttachmentItemStatus[];
  failedCount?: number;
  failedAttachments?: Array<{ id: string; name: string }>;
  onCancel?: () => void;
  onRetry?: () => void;
  onRetryAttachment?: (id: string) => void;
  onCancelAttachment?: (id: string) => void;
  onRetryItem?: (id: string) => void;
  onCancelItem?: (id: string) => void;
}) {
  if (!progress && !items.length && failedCount <= 0 && !failedAttachments.length) return null;
  return <div className="mt-2 space-y-1 text-[12px] tabular-nums text-fg-3" role="status" aria-live="polite">
    {items.length > 0 && <div className="space-y-1">
      {items.map((item) => {
        const percent = item.total ? Math.min(100, Math.round((item.loaded ?? 0) / item.total * 100)) : item.state === 'done' ? 100 : 0;
        const active = item.state === 'reading' || item.state === 'uploading' || item.state === 'submitting';
        return <div key={item.id} className="flex items-center gap-2" data-attachment-state={item.state}>
          <span className="min-w-0 max-w-56 truncate" title={item.name}>{item.name}</span>
          <span className={cn('shrink-0', item.state === 'error' ? 'text-danger' : item.state === 'done' ? 'text-success' : '')}>
            {t(ATTACHMENT_STATE_LABEL[item.state])}{item.state === 'reading' || item.state === 'uploading' ? ` ${percent}%` : ''}
          </span>
          {active && <span className="h-1 w-16 overflow-hidden rounded-full bg-line"><i className="block h-full rounded-full bg-brand transition-[width]" style={{ width: `${percent}%` }} /></span>}
          {item.state === 'error' && onRetryItem && <button type="button" aria-label={t(`重试 ${item.name}`)} onClick={() => onRetryItem(item.id)} className="inline-flex items-center gap-1 text-brand hover:underline"><RotateCcw size={12} />{t(`重试`)}</button>}
          {item.state !== 'done' && onCancelItem && <button type="button" aria-label={t(`取消 ${item.name}`)} onClick={() => onCancelItem(item.id)} className="text-fg-3 hover:underline">{t(`取消`)}</button>}
        </div>;
      })}
    </div>}
    {progress && <div className="flex items-center gap-2"><span>{progress}</span>{onCancel && <button type="button" onClick={onCancel} className="text-brand hover:underline">{t(`取消`)}</button>}</div>}
    {failedCount > 0 && !failedAttachments.length && <div className="flex items-center gap-2"><span>{t(`${failedCount} 个附件读取失败`)}</span><button type="button" onClick={onRetry} className="inline-flex items-center gap-1 text-brand hover:underline"><RotateCcw size={12} />{t("重试")}</button></div>}
    {failedAttachments.map((file) => <span key={file.id} className="inline-flex items-center gap-1.5 rounded bg-sunken px-1.5 py-1">
      <span className="max-w-36 truncate" title={file.name}>{t(`${file.name} 读取失败`)}</span>
      {onRetryAttachment && <button type="button" aria-label={t(`重试 ${file.name}`)} onClick={() => onRetryAttachment(file.id)} className="text-brand hover:underline">{t(`重试`)}</button>}
      {onCancelAttachment && <button type="button" aria-label={t(`取消 ${file.name}`)} onClick={() => onCancelAttachment(file.id)} className="text-fg-3 hover:underline">{t(`取消`)}</button>}
    </span>)}
  </div>;
}

export function ComposerDraftMentions({ mentions, onRemove }: { mentions: MentionItem[]; onRemove?: (item: MentionItem) => void }) {
  if (!mentions.length) return null;
  return <div className="mt-2.5 flex flex-wrap gap-2" aria-label={t("引用的上下文")}>
    {mentions.map((item) => <span key={`${item.kind}:${item.id}`} className="inline-flex max-w-[260px] items-center gap-1 rounded-lg bg-brand-soft py-1 pr-1 pl-2 text-[12.5px] text-fg">
      {item.kind === 'conversation' ? <Hash size={12} className="shrink-0" aria-hidden="true" /> : item.kind === 'quote' ? <Quote size={12} className="shrink-0" aria-hidden="true" /> : <AtSign size={12} className="shrink-0" aria-hidden="true" />}<span className="min-w-0 truncate" title={item.hint ?? item.label}>{item.label}</span>
      <button type="button" aria-label={t(`移除引用 ${item.label}`)} onClick={() => onRemove?.(item)} className="grid size-5 place-items-center rounded-md hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={12} /></button>
    </span>)}
  </div>;
}

export default function Composer(props: ComposerProps) {
  const hero = props.variant === 'hero';
  const [expert] = useExpertMode(backend.apiBaseUrl);
  const [ideConnected, setIdeConnected] = useState(false);
  const [captureWindows, setCaptureWindows] = useState<CaptureWindowOption[]>([]);
  const [windowPickerOpen, setWindowPickerOpen] = useState(false);
  const [recentPickerOpen, setRecentPickerOpen] = useState(false);
  const [selectedRecentIds, setSelectedRecentIds] = useState<string[]>([]);
  const [busyActive, setBusyActive] = useState(false);
  const [prStatus, setPrStatus] = useState<{ number?: number; title?: string; state?: string; failed?: number; conflict?: boolean; reviewDecision?: string; autoFix?: boolean } | null>(null);
  useEffect(() => {
    let live = true;
    const refresh = () => void api<{ connected: boolean }>(backend.apiBaseUrl, '/api/ide/status')
      .then((value) => { if (live) setIdeConnected(value.connected); }).catch(() => { if (live) setIdeConnected(false); });
    const refreshBusy = () => void api<{ busy: boolean }>(backend.apiBaseUrl, '/api/busy')
      .then((value) => { if (live) setBusyActive(value.busy); }).catch(() => { if (live) setBusyActive(false); });
    refresh(); refreshBusy(); const timer = window.setInterval(() => { refresh(); refreshBusy(); }, 5000);
    return () => { live = false; window.clearInterval(timer); };
  }, []);
  useEffect(() => {
    const conversationId = props.contextKey;
    if (!conversationId || conversationId === 'home') { setPrStatus(null); return; }
    let live = true;
    const refresh = () => void api<{ pr?: { number?: number; title?: string; state?: string; reviewDecision?: string } | null; failed?: unknown[]; conflict?: boolean; settings?: { auto_fix?: boolean } }>(
      backend.apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/pr`,
    ).then((value) => {
      if (live) setPrStatus(value.pr ? { ...value.pr, failed: value.failed?.length ?? 0, conflict: value.conflict, autoFix: value.settings?.auto_fix } : null);
    }).catch(() => { if (live) setPrStatus(null); });
    refresh(); const timer = window.setInterval(refresh, 180_000);
    return () => { live = false; window.clearInterval(timer); };
  }, [props.contextKey]);
  const attachIdeContext = async () => {
    try {
      const value = await api<{ file?: string | null; selection?: { text: string; startLine: number; endLine: number } | null; workspace?: string | null }>(backend.apiBaseUrl, '/api/ide/context', { method: 'POST' });
      const context = value.selection
        ? `\n\n[VS Code 选区：${value.file ?? ''}:${value.selection.startLine}-${value.selection.endLine}]\n${value.selection.text}`
        : value.file ? `\n\n[VS Code 当前文件：${value.file}]` : '';
      if (context) props.onChange(`${props.value}${context}`);
    } catch { setIdeConnected(false); }
  };
  const [enterToSend, setEnterToSend] = useState(readEnterToSend);
  useEffect(() => subscribeDesktopPreferences((key) => {
    if (key === ENTER_TO_SEND_KEY) setEnterToSend(readEnterToSend());
  }), []);
  const heldMicPointer = useRef(false);
  const [vimEnabled, setVimEnabled] = useState(() => { try { return localStorage.getItem('atlas.preference.vim-mode') === 'true'; } catch { return false; } });
  const [vimMode, setVimMode] = useState<'normal' | 'insert' | 'visual'>(() => { try { return localStorage.getItem('atlas.preference.vim-mode') === 'true' ? 'normal' : 'insert'; } catch { return 'insert'; } });
  const [stashOpen, setStashOpen] = useState(false);
  const stashKey = `atlas.input-stash.${props.contextKey || 'home'}`;
  const readStash = () => { try { const value: unknown = JSON.parse(localStorage.getItem(stashKey) ?? '[]'); return Array.isArray(value) ? value.filter((item): item is { id: string; text: string; createdAt: string } => Boolean(item && typeof item.id === 'string' && typeof item.text === 'string')) : []; } catch { return []; } };
  const [stashes, setStashes] = useState(readStash);
  const [showShortcutHints, setShowShortcutHints] = useState(readShortcutHints);
  const textRef = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const toggle = () => { const enabled = localStorage.getItem('atlas.preference.vim-mode') === 'true'; setVimEnabled(enabled); setVimMode(enabled ? 'normal' : 'insert'); vimOperator.current = null; };
    const openStash = () => { setStashes(readStash()); setStashOpen(true); };
    window.addEventListener('atlas:vim-toggle', toggle);
    window.addEventListener('atlas:open-input-stash', openStash);
    return () => { window.removeEventListener('atlas:vim-toggle', toggle); window.removeEventListener('atlas:open-input-stash', openStash); };
  }, [stashKey]);
  useEffect(() => setStashes(readStash()), [stashKey]);
  const saveStash = () => {
    if (!props.value.trim()) { setStashOpen(true); setStashes(readStash()); return; }
    const next = [...readStash(), { id: crypto.randomUUID(), text: props.value, createdAt: new Date().toISOString() }].slice(-30);
    try { localStorage.setItem(stashKey, JSON.stringify(next)); } catch { /* local storage unavailable */ }
    setStashes(next); props.onChange(''); setStashOpen(true);
  };
  const restoreStash = (id: string) => {
    const item = stashes.find((entry) => entry.id === id); if (!item) return;
    props.onChange(item.text); const next = stashes.filter((entry) => entry.id !== id);
    try { localStorage.setItem(stashKey, JSON.stringify(next)); } catch { /* local storage unavailable */ }
    setStashes(next); setStashOpen(false); window.requestAnimationFrame(() => textRef.current?.focus());
  };
  const deleteStash = (id: string) => {
    const next = stashes.filter((entry) => entry.id !== id); setStashes(next);
    try { localStorage.setItem(stashKey, JSON.stringify(next)); } catch { /* local storage unavailable */ }
  };
  const valueRef = useRef(props.value);
  valueRef.current = props.value;
  const textareaId = useId();
  const suggestionListId = useId();
  const fileRef = useRef<HTMLInputElement>(null);
  const intent = guessIntent(props.value);
  const attachmentBlocked = Boolean(props.attachmentProgress || (props.failedAttachmentCount ?? 0) > 0
    || props.attachmentItems?.some((item) => item.state !== 'done'));
  const canSend = !attachmentBlocked && Boolean(props.value.trim() || props.attachments.length || props.files?.length || props.mentions?.length);
  const storeWorkspaceRoot = useAtlasStore((state) => props.workspaceRoot ?? composerWorkspaceRoot(state));
  // 连接状态这类重要提示优先显示；意图提示只在它后面补位，不把它挤掉。
  const hint = props.listening ? '正在听你说…' : props.status || intent?.note || '';

  // ↑ 召回已发送的消息：浏览时草稿先存起来，↓ 回到末尾或失焦时放回来。
  const historyRef = useRef<string[]>([]);
  const historyDraftRef = useRef('');
  const [historyIndex, setHistoryIndex] = useState<number | null>(null);
  const slashHistoryRef = useRef<string[]>([]);
  const slashHistoryDraftRef = useRef('');
  const [slashHistoryIndex, setSlashHistoryIndex] = useState<number | null>(null);
  const vimOperator = useRef<'d' | 'y' | 'c' | null>(null);
  const vimAnchor = useRef(0);
  const vimRegister = useRef('');
  const vimUndo = useRef<string[]>([]);
  useEffect(() => {
    historyRef.current = readHistory(storeWorkspaceRoot);
    slashHistoryRef.current = readSlashHistory(storeWorkspaceRoot);
    setHistoryIndex(null);
    setSlashHistoryIndex(null);
  }, [storeWorkspaceRoot]);
  useEffect(() => {
    const refresh = () => setShowShortcutHints(readShortcutHints());
    window.addEventListener('atlas:shortcut-hints', refresh);
    return () => window.removeEventListener('atlas:shortcut-hints', refresh);
  }, []);
  const recallHistory = (step: -1 | 1) => {
    const history = historyRef.current;
    if (!history.length) return;
    if (historyIndex === null) {
      if (step === 1 || props.value) return; // 只有输入框为空时 ↑ 才开始召回
      historyDraftRef.current = props.value;
      setHistoryIndex(history.length - 1);
      props.onChange(history[history.length - 1]);
      return;
    }
    const next = historyIndex + step;
    if (next >= history.length) { setHistoryIndex(null); props.onChange(historyDraftRef.current); return; }
    setHistoryIndex(Math.max(0, next));
    props.onChange(history[Math.max(0, next)]);
  };

  useLayoutEffect(() => {
    const el = textRef.current;
    if (!el) return;
    // Empty: fall back to the CSS min-height. Chrome counts the placeholder in scrollHeight,
    // which measures absurdly tall before the layout width settles.
    if (!props.value) { el.style.height = ''; return; }
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, hero ? 240 : 200)}px`;
  }, [props.value, hero]);
  useEffect(() => { if (props.autoFocus) textRef.current?.focus(); }, [props.autoFocus]);

  const [cursor, setCursor] = useState(0);
  const [screenReaderMode, setScreenReaderMode] = useState(readScreenReaderMode);
  const [suggestionAnnouncement, setSuggestionAnnouncement] = useState('');
  const [screenReaderModeNotice, setScreenReaderModeNotice] = useState('');
  const suggestionWasOpenRef = useRef(false);
  const [enhancing, setEnhancing] = useState(false);
  const [enhanceStatus, setEnhanceStatus] = useState('');
  const [rewritePreview, setRewritePreview] = useState<{ mode: 'prompt' | 'answer'; base: string; text: string } | null>(null);
  const [dragging, setDragging] = useState(false);
  const [found, setFound] = useState<MentionItem[]>([]);
  const [collapsedMentionGroups, setCollapsedMentionGroups] = useState<Record<string, boolean>>({});
  const [previewIndex, setPreviewIndex] = useState<number | null>(null);
  const [shortcutHelpOpen, setShortcutHelpOpen] = useState(false);
  const [shellConfirmation, setShellConfirmation] = useState<string | null>(null);
  const shortcutHelpButtonRef = useRef<HTMLButtonElement>(null);
  // The tool row drops lower-priority controls into an overflow menu as it narrows,
  // so attach/send/model/permission controls never scroll out of reach.
  const toolsRef = useRef<HTMLDivElement>(null);
  const toolItemRefs = useRef(new Map<string, HTMLDivElement>());
  const toolWidthsRef = useRef<Record<string, number>>({});
  const [visibleToolIds, setVisibleToolIds] = useState<string[] | null>(null);
  const [toolOverflowOpen, setToolOverflowOpen] = useState(false);
  const toolOverflowRef = useRef<HTMLDivElement>(null);
  const toolItems = useMemo<ComposerToolItem[]>(
    () => props.toolItems ?? (props.tools ? [{ id: 'legacy-tools', priority: 0, node: props.tools }] : []),
    [props.toolItems, props.tools],
  );
  const toolSignature = toolItems.map((item) => item.id).join('|');
  const toolItemsRef = useRef(toolItems);
  toolItemsRef.current = toolItems;
  const renderedToolIds = new Set(visibleToolIds ?? []);
  // Newly mounted controls have no cached width yet; render them once so they
  // can be measured before the next fit decision hides them again.
  for (const item of toolItems) if (!(item.id in toolWidthsRef.current)) renderedToolIds.add(item.id);
  const renderedToolItems = toolItems.filter((item) => renderedToolIds.has(item.id));
  const hiddenToolItems = toolItems.filter((item) => !renderedToolIds.has(item.id));
  const measureTools = useCallback(() => {
    const row = toolsRef.current;
    const items = toolItemsRef.current;
    if (!row || !items.length) return;
    const hadUnmeasured = items.some((item) => !(item.id in toolWidthsRef.current));
    for (const [id, element] of toolItemRefs.current) {
      if (element.offsetWidth > 0) toolWidthsRef.current[id] = element.offsetWidth;
    }
    const fitted = fitComposerToolIds(row.clientWidth, toolWidthsRef.current, items);
    setVisibleToolIds((current) => hadUnmeasured
      ? [...fitted.visible]
      : current && current.length === fitted.visible.length && current.every((id, index) => id === fitted.visible[index]) ? current : fitted.visible);
    if (!fitted.hidden.length) setToolOverflowOpen(false);
  }, []);
  useLayoutEffect(() => { measureTools(); }, [measureTools, toolSignature]);
  useEffect(() => {
    const row = toolsRef.current;
    if (!row || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measureTools);
    observer.observe(row);
    for (const child of Array.from(row.children)) observer.observe(child);
    measureTools();
    return () => observer.disconnect();
  }, [measureTools, toolSignature]);
  useEffect(() => {
    if (!toolOverflowOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Element | null;
      if (toolOverflowRef.current?.contains(target as Node | null)) return;
      if (target?.closest?.('[data-radix-popper-content-wrapper]')) return;
      setToolOverflowOpen(false);
    };
    document.addEventListener('pointerdown', onPointerDown);
    return () => document.removeEventListener('pointerdown', onPointerDown);
  }, [toolOverflowOpen]);
  const shortcutHelpCloseRef = useRef<HTMLButtonElement>(null);
  const previewOpen = previewIndex !== null;
  const previewTriggerRef = useRef<HTMLButtonElement | null>(null);
  const previewCloseRef = useRef<HTMLButtonElement | null>(null);
  const registeredCommands = useMemo(() => registerSlashCommands(props.commands ?? []).map((command) => resolveSlashAvailability(command, props.commandAvailability ?? { hasConversation: true, busy: false })), [props.commands, props.commandAvailability]);
  const slashFrequency = commandFrequency(slashHistoryRef.current);
  const [dismissedSuggestions, setDismissedSuggestions] = useState<string | null>(null);
  const [caret, setCaret] = useState<number | null>(null);
  const [composing, setComposing] = useState(false);
  const [mentionLookup] = useState(() => new LatestComposerLookup());
  const suggestionsDismissed = composing || dismissedSuggestions === props.value;
  const commandMatches = suggestionsDismissed ? [] : matchSlashCommands(props.value, registeredCommands, slashFrequency);
  const parsedMention = composerMentionAt(props.value, Math.min(caret ?? props.value.length, props.value.length), composing);
  const builtInMentionFinder = useMemo(
    () => storeWorkspaceRoot
      ? (trigger: '@' | '#', query: string, signal?: AbortSignal): Promise<MentionItem[]> =>
        trigger === '@' ? findWorkspaceFileMentions(storeWorkspaceRoot, query, 8, signal) : Promise.resolve([])
      : undefined,
    [storeWorkspaceRoot],
  );
  const mentionFinder = useMemo(() => {
    if (!props.findMentions) return builtInMentionFinder;
    if (!builtInMentionFinder) return props.findMentions;
    const hostFinder = props.findMentions;
    return async (trigger: '@' | '#', query: string, signal?: AbortSignal): Promise<MentionItem[]> => {
      const items = await hostFinder(trigger, query, signal).catch(() => [] as MentionItem[]);
      // Host finders may only search files once a query exists; fill a bare `@`
      // from the workspace tree and keep the host's sessions/resources after it.
      if (trigger !== '@' || query.trim() !== '' || items.some((item) => item.kind === 'file')) return items;
      signal?.throwIfAborted();
      const files = await builtInMentionFinder('@', query, signal);
      return [...files, ...items].slice(0, 120);
    };
  }, [props.findMentions, builtInMentionFinder]);
  const mention = parsedMention?.trigger === '$' || mentionFinder ? parsedMention : null;
  const skillMatches = useMemo(
    () => mention?.trigger === '$' ? matchSkillSuggestions(mention.query, props.commands ?? []) : [],
    [mention?.query, mention?.trigger, props.commands],
  );
  const skillCallPreview = useMemo(
    () => selectedSkillCalls(props.value, props.commands ?? []),
    [props.value, props.commands],
  );
  const mentionKey = mention ? `${mention.trigger}${mention.query}` : '';
  useEffect(() => {
    if (!mention || mention.trigger === '$' || !mentionFinder) { setFound([]); return; }
    const trigger = mention.trigger;
    const query = mention.query;
    const timer = window.setTimeout(() => {
      void mentionLookup.run((signal) => mentionFinder(trigger, query, signal)).then((result) => {
        if (result.status === 'current') setFound(result.value.slice(0, 120));
      }).catch(() => undefined);
    }, 120);
    return () => { window.clearTimeout(timer); mentionLookup.cancel(); };
  }, [mentionKey, mention?.trigger, mention?.query, mentionFinder, mentionLookup]);
  // Slash commands and mentions share one popup; a draft can only be in one of the two states.
  const suggestionCandidates: ComposerSuggestion[] = suggestionsDismissed ? [] : commandMatches.length
    ? commandMatches
    : mention?.trigger === '$' ? skillMatches : mention ? found : [];
  const matches = suggestionCandidates.filter((item) => !('kind' in item && item.group && collapsedMentionGroups[item.group]));
  const matchCount = matches.length;
  const suggestionRows = buildSuggestionRows(suggestionCandidates, collapsedMentionGroups);
  const activeSuggestion = matchCount ? matches[Math.min(cursor, matchCount - 1)] : null;
  const activeSuggestionLabel = activeSuggestion?.label ?? '';
  const activeSuggestionHint = activeSuggestion?.hint ?? '';
  useEffect(() => setCursor(0), [matches.length, props.value]);
  useEffect(() => {
    if (!screenReaderMode) {
      suggestionWasOpenRef.current = matchCount > 0;
      setSuggestionAnnouncement('');
      return;
    }
    if (!matchCount) {
      const wasOpen = suggestionWasOpenRef.current;
      suggestionWasOpenRef.current = false;
      if (!wasOpen) { setSuggestionAnnouncement(''); return; }
      setSuggestionAnnouncement('建议列表已关闭。');
      const timer = window.setTimeout(() => setSuggestionAnnouncement(''), 1400);
      return () => window.clearTimeout(timer);
    }
    suggestionWasOpenRef.current = true;
    const timer = window.setTimeout(() => {
      const hintText = activeSuggestionHint ? `，${activeSuggestionHint}` : '';
      setSuggestionAnnouncement(`建议列表，共 ${matchCount} 项。第 ${Math.min(cursor, matchCount - 1) + 1} 项：${activeSuggestionLabel}${hintText}。焦点保留在消息输入框。使用上下方向键浏览，Enter 选择，Escape 关闭。`);
    }, 100);
    return () => window.clearTimeout(timer);
  }, [screenReaderMode, matchCount, cursor, activeSuggestionLabel, activeSuggestionHint]);
  useEffect(() => {
    if (!screenReaderMode || !screenReaderModeNotice) return;
    const timer = window.setTimeout(() => setScreenReaderModeNotice(''), 1800);
    return () => window.clearTimeout(timer);
  }, [screenReaderMode, screenReaderModeNotice]);
  useEffect(() => {
    if (!previewOpen) return;
    previewCloseRef.current?.focus();
    const layerId = `composer-preview-${textareaId}`;
    const removeEscape = registerEscapeHandler(layerId, ESCAPE_PRIORITY.overlay, () => {
      setPreviewIndex(null);
      window.requestAnimationFrame(() => previewTriggerRef.current?.focus());
    });
    const onPreviewArrow = (event: globalThis.KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if (!isTopEscapeLayer(ESCAPE_PRIORITY.overlay, layerId)) return;
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      if (!props.attachments.length) return;
      event.preventDefault();
      if (event.key === 'ArrowLeft') setPreviewIndex((index) => index === null ? null : (index - 1 + props.attachments.length) % props.attachments.length);
      else setPreviewIndex((index) => index === null ? null : (index + 1) % props.attachments.length);
    };
    window.addEventListener('keydown', onPreviewArrow);
    return () => { removeEscape(); window.removeEventListener('keydown', onPreviewArrow); };
  }, [previewOpen, props.attachments.length, textareaId]);
  useEffect(() => {
    if (!shortcutHelpOpen) return;
    const frame = window.requestAnimationFrame(() => shortcutHelpCloseRef.current?.focus());
    return () => window.cancelAnimationFrame(frame);
  }, [shortcutHelpOpen]);
  useEffect(() => {
    if (previewIndex !== null && previewIndex >= props.attachments.length) {
      setPreviewIndex(props.attachments.length ? props.attachments.length - 1 : null);
    }
  }, [previewIndex, props.attachments.length]);
  useEffect(() => {
    if (!matchCount) return;
    return registerEscapeHandler(`composer-suggestions-${textareaId}`, ESCAPE_PRIORITY.narrowOverlay, () => {
      setDismissedSuggestions(valueRef.current);
    });
  }, [matchCount, textareaId]);

  const runCommand = (command: SlashCommand) => {
    if (command.disabledReason) return;
    const argument = props.value.replace(/^\s*\/\S*\s?/, '');
    slashHistoryRef.current = appendSlashHistory(`${command.label}${argument ? ` ${argument}` : ''}`, storeWorkspaceRoot);
    setSlashHistoryIndex(null);
    props.onChange('');
    command.run(argument);
  };
  const replaceMention = (replacement: string) => {
    if (!mention) return;
    const nextCaret = mention.start + replacement.length;
    props.onChange(props.value.slice(0, mention.start) + replacement + props.value.slice(mention.end));
    setCaret(nextCaret);
    requestAnimationFrame(() => textRef.current?.setSelectionRange(nextCaret, nextCaret));
  };
  const choose = (item: SlashCommand | MentionItem | SkillSuggestion) => {
    if ('skillName' in item) {
      if (mention?.trigger === '$') replaceMention(`$${item.skillName} `);
      textRef.current?.focus();
      return;
    }
    if ('run' in item) { runCommand(item); return; }
    replaceMention('');
    props.onAddMention?.(item);
    textRef.current?.focus();
  };
  const openAttachmentPreview = (index: number, trigger: HTMLButtonElement) => {
    previewTriggerRef.current = trigger;
    setPreviewIndex(index);
  };
  const closeAttachmentPreview = () => {
    setPreviewIndex(null);
    window.requestAnimationFrame(() => previewTriggerRef.current?.focus());
  };
  const submit = (event?: FormEvent, confirmedShell = false) => {
    event?.preventDefault();
    // `/plan` is an exact action even when the suggestion cursor points at a
    // fuzzy match; the command itself decides toggle vs. plan-and-submit.
    const planArgument = planShortcutArgument(props.value);
    const exactPlan = planArgument !== null
      ? registeredCommands.find((command) => command.id === 'plan')
      : undefined;
    if (exactPlan && !exactPlan.disabledReason) { runCommand(exactPlan); return; }
    // Exact, argument-free built-ins are commands even if the suggestion cursor
    // currently points at another fuzzy match (e.g. `/title`).
    const exactTitle = props.value.trim() === '/title'
      ? registeredCommands.find((command) => command.id === 'title' && command.label === '/title' && !command.takesArgument)
      : undefined;
    if (exactTitle) { runCommand(exactTitle); return; }
    if (matches.length) { choose(matches[Math.min(cursor, matches.length - 1)]); return; }
    if (canSend) {
      const shellCommand = props.value.trim();
      if (!confirmedShell && props.variant === 'dock' && shellCommand.startsWith('!') && shellCommand.length > 1) {
        setShellConfirmation(shellCommand.slice(1).trim());
        return;
      }
      historyRef.current = appendHistory(props.value, storeWorkspaceRoot);
      setHistoryIndex(null);
      props.onSubmit();
    }
  };
  const enhancePrompt = async () => {
    if (!props.onEnhancePrompt || !props.value.trim() || enhancing) return;
    const original = props.value;
    setEnhancing(true);
    setEnhanceStatus('正在改写提示词…');
    try {
      const rewritten = await props.onEnhancePrompt(original);
      if (valueRef.current !== original) {
        setEnhanceStatus('草稿在改写期间有变化，已保留当前内容；需要时请再次改写。');
        return;
      }
      if (!rewritten.trim()) throw new Error(t("没有收到改写内容"));
      setRewritePreview({ mode: 'prompt', base: original, text: rewritten.trim() });
      setEnhanceStatus('改写内容已生成，请预览后选择替换或追加。');
    } catch (error) {
      setEnhanceStatus(`改写失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setEnhancing(false);
    }
  };
  const refineLastAnswer = async () => {
    if (!props.onRefineLastAnswer || enhancing) return;
    const original = props.value;
    setEnhancing(true);
    setEnhanceStatus('正在精修上一条回答…');
    try {
      const rewritten = await props.onRefineLastAnswer();
      if (valueRef.current !== original) {
        setEnhanceStatus('草稿在精修期间有变化，已保留当前内容；需要时请再次精修。');
        return;
      }
      if (!rewritten.trim()) throw new Error(t("没有收到精修内容"));
      setRewritePreview({ mode: 'answer', base: original, text: rewritten.trim() });
      setEnhanceStatus('精修内容已生成，请预览后选择替换或追加。');
    } catch (error) {
      setEnhanceStatus(`精修失败：${error instanceof Error ? error.message : String(error)}`);
    } finally { setEnhancing(false); }
  };
  const applyRewrite = (append: boolean) => {
    if (!rewritePreview) return;
    if (valueRef.current !== rewritePreview.base) {
      setEnhanceStatus('草稿已变化，未覆盖当前内容；请重新生成预览。');
      setRewritePreview(null);
      return;
    }
    props.onChange(applyRewrittenDraft(valueRef.current, rewritePreview.text, append));
    setRewritePreview(null);
    setEnhanceStatus(append ? '已将改写内容追加到草稿。' : '已用改写内容替换草稿。');
    requestAnimationFrame(() => textRef.current?.focus());
  };
  const toggleScreenReaderMode = () => {
    const next = !screenReaderMode;
    try { localStorage.setItem(SCREEN_READER_MODE_KEY, String(next)); } catch { /* storage unavailable */ }
    setScreenReaderMode(next);
    setScreenReaderModeNotice(next ? '屏幕阅读增强已开启。运行和提示状态、建议项会自动播报。' : '');
  };
  const onShortcutHelpOpenChange = (open: boolean) => {
    setShortcutHelpOpen(open);
    if (!open) window.requestAnimationFrame(() => shortcutHelpButtonRef.current?.focus());
  };
  const shortcutRows = [
    { keys: 'Enter', description: t("发送消息；建议列表打开时选择当前项。") },
    { keys: 'Shift + Enter', description: t("在消息中插入换行。") },
    { keys: '↑ / ↓', description: t("建议列表打开时浏览选项；建议列表关闭且输入框为空时，↑ 回看已发送消息，翻阅期间 ↓ 返回较新的消息或原草稿。") },
    { keys: 'Tab', description: t("建议列表打开时补全或选择当前建议。") },
    { keys: 'Escape', description: t("关闭建议列表；图片预览打开时关闭预览。") },
    { keys: 'Alt + Shift + A', description: t("把当前选中的页面或对话文字放入消息草稿。") },
    ...(props.onCyclePermission ? [{ keys: 'Shift + Tab', description: t("在会话输入框内循环切换权限模式。") }] : []),
    ...(props.attachments.length > 1 ? [{ keys: '← / →', description: t("在多张图片的预览中切换图片。") }] : []),
  ];
  const onKey = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (vimEnabled && !isImeComposing(event)) {
      const textarea = event.currentTarget;
      const value = props.value;
      const position = textarea.selectionStart;
      const select = (start: number, end = start) => window.requestAnimationFrame(() => {
        const limit = textarea.value.length;
        textarea.setSelectionRange(Math.max(0, Math.min(limit, start)), Math.max(0, Math.min(limit, end)));
      });
      const edit = (next: string, caret: number) => { vimUndo.current.push(value); if (vimUndo.current.length > 100) vimUndo.current.shift(); props.onChange(next); select(caret); };
      const { start: lineStart, end: lineEnd } = lineBounds(value, position);
      const move = (key: string) => moveVimCursor(value, position, key);
      if (event.key === 'Escape') {
        event.preventDefault(); setVimMode('normal'); vimOperator.current = null; select(position); return;
      }
      if (vimMode !== 'insert') {
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        if (event.key === 'Enter' || event.key === 'Tab' || event.key === 'ArrowUp' || event.key === 'ArrowDown') return;
        event.preventDefault();
        if (vimMode === 'normal' && (event.key === 'i' || event.key === 'a' || event.key === 'A' || event.key === 'I' || event.key === 'o' || event.key === 'O')) {
          let at = position;
          if (event.key === 'a') at = Math.min(value.length, position + 1);
          if (event.key === 'A') at = lineEnd;
          if (event.key === 'I') at = lineStart;
          if (event.key === 'o' || event.key === 'O') {
            const insertion = event.key === 'o' ? (lineEnd < value.length ? lineEnd + 1 : value.length) : lineStart;
            const prefix = event.key === 'o' && insertion === value.length && value.length ? '\n' : '';
            const next = value.slice(0, insertion) + prefix + '\n' + value.slice(insertion);
            edit(next, insertion + prefix.length); at = insertion + prefix.length;
          }
          setVimMode('insert'); select(at); return;
        }
        if (vimMode === 'normal' && event.key === 'v') { vimAnchor.current = position; setVimMode('visual'); select(position, Math.min(value.length, position + 1)); return; }
        if (vimMode === 'visual' && event.key === 'v') { setVimMode('normal'); select(position); return; }
        if (vimMode === 'visual' && ['d', 'x', 'y', 'c'].includes(event.key)) {
          const start = Math.min(textarea.selectionStart, textarea.selectionEnd); const end = Math.max(textarea.selectionStart, textarea.selectionEnd);
          vimRegister.current = value.slice(start, end);
          if (event.key === 'y') { setVimMode('normal'); select(start); return; }
          edit(value.slice(0, start) + value.slice(end), start); setVimMode(event.key === 'c' ? 'insert' : 'normal'); return;
        }
        if (event.key === 'd' || event.key === 'y' || event.key === 'c') {
          if (vimOperator.current === event.key) {
            const result = applyVimOperator(value, position, event.key, event.key);
            if (result) {
              vimRegister.current = result.register;
              if (event.key !== 'y') edit(result.value, result.caret); else select(result.caret);
              if (result.enterInsert) setVimMode('insert');
            }
            vimOperator.current = null; return;
          }
          vimOperator.current = event.key; return;
        }
        if (vimOperator.current) {
          const operator = vimOperator.current; vimOperator.current = null;
          const result = applyVimOperator(value, position, operator, event.key);
          if (!result) return;
          vimRegister.current = result.register;
          if (operator === 'y') select(result.caret);
          else { edit(result.value, result.caret); if (result.enterInsert) setVimMode('insert'); }
          return;
        }
        if (event.key === 'x' && position < value.length) { vimRegister.current = value[position]; edit(value.slice(0, position) + value.slice(position + 1), position); return; }
        if (event.key === 'p' || event.key === 'P') {
          if (vimRegister.current) { const at = event.key === 'p' ? Math.min(value.length, position + 1) : position; edit(value.slice(0, at) + vimRegister.current + value.slice(at), at + vimRegister.current.length); }
          return;
        }
        if (event.key === 'u' && vimUndo.current.length) { const previous = vimUndo.current.pop()!; props.onChange(previous); select(Math.min(position, previous.length)); return; }
        if (event.key === 'Escape') { setVimMode('normal'); vimOperator.current = null; select(position); return; }
        if (['h', 'j', 'k', 'l', '0', '$', 'w', 'b', 'e', 'Home', 'End'].includes(event.key)) {
          const next = move(event.key); if (vimMode === 'visual') select(vimAnchor.current, Math.max(next, Math.min(value.length, next + (next >= vimAnchor.current ? 1 : 0)))); else select(next); return;
        }
        return;
      }
    }
    if (event.key === 'Tab' && event.shiftKey && props.onCyclePermission) {
      event.preventDefault();
      props.onCyclePermission();
      return;
    }
    const slashPrefix = /^\/(\S*)(?:\s[\s\S]*)?$/.exec(props.value);
    if (!isImeComposing(event) && slashPrefix
      && (event.key === 'ArrowUp' || (event.key === 'ArrowDown' && slashHistoryIndex !== null))) {
      const prefix = `/${slashPrefix[1].toLocaleLowerCase()}`;
      const candidates = slashHistoryRef.current.filter((item) => item.toLocaleLowerCase().startsWith(prefix));
      if (candidates.length) {
        event.preventDefault();
        if (slashHistoryIndex === null) slashHistoryDraftRef.current = props.value;
        const nextIndex = slashHistoryIndex === null
          ? candidates.length - 1
          : event.key === 'ArrowUp'
            ? Math.max(0, slashHistoryIndex - 1)
            : slashHistoryIndex + 1 >= candidates.length ? null : slashHistoryIndex + 1;
        setSlashHistoryIndex(nextIndex);
        props.onChange(nextIndex === null ? slashHistoryDraftRef.current : candidates[nextIndex]);
        return;
      }
    }
    if (event.key === 'Escape' && slashHistoryIndex !== null) {
      event.preventDefault(); setSlashHistoryIndex(null); props.onChange(slashHistoryDraftRef.current); return;
    }
    if (event.key === 'Escape' && !matches.length && suggestionCandidates.length && !isImeComposing(event)) {
      event.preventDefault(); setDismissedSuggestions(props.value); return;
    }
    if (matches.length && !isImeComposing(event)) {
      if (event.key === 'ArrowDown') { event.preventDefault(); setCursor((value) => (value + 1) % matches.length); return; }
      if (event.key === 'ArrowUp') { event.preventDefault(); setCursor((value) => (value - 1 + matches.length) % matches.length); return; }
      if (event.key === 'Tab') {
        event.preventDefault();
        const item = matches[cursor];
        if ('skillName' in item) choose(item);
        else if ('run' in item && !item.disabledReason) props.onChange(`${item.label}${item.takesArgument ? ' ' : ''}`);
        else choose(item);
        return;
      }
      // Escape closes the popup but keeps the draft; editing resumes suggestions.
      if (event.key === 'Escape') { event.preventDefault(); setDismissedSuggestions(props.value); return; }
    }
    // `/` 菜单打开时不抢方向键；空输入框按 ↑ 召回上一条已发送的消息，↓ 往回翻。
    if (!isImeComposing(event) && !matches.length) {
      if (event.key === 'ArrowUp') { recallHistory(-1); if (historyIndex !== null || !props.value) event.preventDefault(); return; }
      if (event.key === 'ArrowDown') { const browsing = historyIndex !== null; if (browsing) event.preventDefault(); recallHistory(1); return; }
    }
    if (isSubmitEnter(event)
      && ((enterToSend && !event.shiftKey) || (!enterToSend && event.ctrlKey))) { event.preventDefault(); submit(); }
  };
  const droppedItems = async (dataTransfer: DataTransfer) => {
    const result = await readDroppedItems(dataTransfer);
    if (result.folders.length) props.onPickFolders?.(result.folders);
    if (result.files.length) props.onPickImages(result.files);
  };

  return <form onSubmit={submit} data-expert={expert || undefined}
    data-atlas-file-drop-zone="true"
    onDragOver={(event) => { if (!hasFileDropPayload(event.dataTransfer)) return; event.preventDefault(); setDragging(true); }}
    onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false); }}
    onDrop={(event) => { if (!hasFileDropPayload(event.dataTransfer)) return; event.preventDefault(); event.stopPropagation(); setDragging(false); void droppedItems(event.dataTransfer); }}
    className={cn('composer-shell relative rounded-2xl bg-raised p-2.5',
      expert && 'shadow-[var(--shadow-raised),0_0_0_1.5px_var(--brand-soft)]',
      dragging && 'shadow-[var(--shadow-raised),0_0_0_2px_var(--brand)]')}>
    {suggestionCandidates.length > 0 && <div id={suggestionListId} role="listbox" aria-label={mention && !commandMatches.length ? (mention.trigger === '@' ? '引用文件' : mention.trigger === '#' ? '引用对话' : '技能文本提及') : '命令'} className="pop scroll-contain absolute right-0 bottom-[calc(100%+8px)] left-0 z-30 max-h-[300px] overflow-auto rounded-xl p-1.5">
      {suggestionRows.map((row) => row.type === 'group'
        ? <button key={row.key} type="button" aria-expanded={!row.collapsed} onMouseDown={(event) => event.preventDefault()}
          onClick={() => setCollapsedMentionGroups((current) => ({ ...current, [row.group]: !current[row.group] }))}
          className="flex w-full items-center gap-1.5 rounded-lg px-2.5 pt-1.5 pb-1 text-left text-[11.5px] font-medium text-fg-3 hover:bg-hover">
          {row.collapsed ? <ChevronRight size={12} /> : <ChevronDown size={12} />}
          <span className="min-w-0 truncate">{row.label}</span>
          {row.current && <span className="shrink-0 rounded bg-brand-soft px-1.5 py-0.5 text-[10px] text-brand">{row.group.startsWith('project:') ? t('当前项目') : t('当前工作区')}</span>}
          <span className="ml-auto shrink-0 tabular-nums">{row.count}</span>
        </button>
        : <button id={`${suggestionListId}-${row.index}`} key={row.key} type="button" role="option"
          disabled={'disabledReason' in row.item && Boolean(row.item.disabledReason)}
          aria-selected={row.index === cursor} aria-posinset={row.index + 1} aria-setsize={matchCount} tabIndex={screenReaderMode ? -1 : undefined}
          onMouseMove={() => setCursor(row.index)} onMouseDown={(event) => { event.preventDefault(); choose(row.item); }}
          className={cn('flex w-full items-center gap-3 rounded-lg px-2.5 py-2 text-left text-[13.5px] focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:cursor-not-allowed disabled:opacity-45', row.index === cursor && 'bg-selected')}>
          {'skillName' in row.item ? <span className="flex shrink-0 items-center gap-1.5 font-mono text-[13px] text-fg"><Sparkles size={13} className="text-brand" />{row.item.label}</span>
            : 'run' in row.item ? <span className="shrink-0 font-mono text-[13px] text-fg">{row.item.label}</span>
            : <span className="flex min-w-0 shrink-0 items-center gap-1.5 text-fg">{row.item.kind === 'conversation' ? <Hash size={13} className="text-fg-3" /> : <AtSign size={13} className="text-fg-3" />}<span className="max-w-[260px] truncate" title={row.item.hint ?? row.item.label}>{row.item.label}</span></span>}
          {('run' in row.item || 'skillName' in row.item) && row.item.source && <span className="shrink-0 rounded bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3">{row.item.source}</span>}
          {('run' in row.item || 'skillName' in row.item) && row.item.group && <span className="shrink-0 rounded bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3">{row.item.group}</span>}
          {'run' in row.item && row.item.takesArgument && <span className="shrink-0 font-mono text-[11px] text-fg-3">{`<${row.item.argumentHint || t("参数")}>`}</span>}
          {row.item.hint && <span className="min-w-0 truncate text-[12.5px] text-fg-3">{'run' in row.item ? row.item.disabledReason || row.item.hint : row.item.hint}</span>}
        </button>)}
    </div>}
    {dragging && <div className="pointer-events-none absolute inset-0 z-20 grid place-items-center rounded-[inherit] bg-brand-soft text-[13.5px] font-medium text-fg">{t(`松开添加附件`)}</div>}
    {props.header}
    <textarea id={textareaId} ref={textRef} value={props.value} rows={1} placeholder={props.placeholder.replace(/\.{3}/g, '…')} aria-label={t("消息内容")}
      aria-describedby={screenReaderMode ? `${textareaId}-help ${textareaId}-screen-reader-help` : `${textareaId}-help ${textareaId}-status`}
      aria-keyshortcuts={screenReaderMode && matches.length ? 'ArrowDown ArrowUp Enter Escape' : undefined}
      aria-autocomplete={suggestionCandidates.length ? 'list' : undefined}
      aria-expanded={suggestionCandidates.length > 0} aria-controls={suggestionCandidates.length ? suggestionListId : undefined}
      aria-activedescendant={matches.length ? `${suggestionListId}-${Math.min(cursor, matches.length - 1)}` : undefined}
      onChange={(event) => { setCaret(event.currentTarget.selectionStart); props.onChange(event.currentTarget.value); props.onSelectionChange?.(event.currentTarget.selectionStart, event.currentTarget.selectionEnd); }}
      onSelect={(event) => { setCaret(event.currentTarget.selectionStart); props.onSelectionChange?.(event.currentTarget.selectionStart, event.currentTarget.selectionEnd); }}
      onKeyUp={(event) => { setCaret(event.currentTarget.selectionStart); props.onSelectionChange?.(event.currentTarget.selectionStart, event.currentTarget.selectionEnd); }}
      onPointerUp={(event) => { setCaret(event.currentTarget.selectionStart); props.onSelectionChange?.(event.currentTarget.selectionStart, event.currentTarget.selectionEnd); }}
      onCompositionStart={() => setComposing(true)}
      onCompositionEnd={(event) => { setComposing(false); setCaret(event.currentTarget.selectionStart); props.onSelectionChange?.(event.currentTarget.selectionStart, event.currentTarget.selectionEnd); }}
      onKeyDown={onKey}
      onBlur={() => {
        // 正在翻发送历史时点到别处：结束翻阅，把原来的草稿放回来。
        if (historyIndex === null) return;
        setHistoryIndex(null);
        props.onChange(historyDraftRef.current);
      }}
      onPaste={(event) => {
        if (event.clipboardData.files.length) { event.preventDefault(); props.onPickImages(event.clipboardData.files); return; }
        const text = event.clipboardData.getData('text');
        if (props.onLongPaste && text.length > LONG_PASTE) { event.preventDefault(); props.onLongPaste(text); }
      }}
      className={cn('block w-full resize-none border-0 bg-transparent p-0 text-[14.5px] leading-[1.6] text-fg outline-none placeholder:text-fg-3',
        hero ? 'min-h-[60px]' : 'min-h-[26px]')} />
    <span id={`${textareaId}-help`} className="sr-only">{t(`按 Enter 发送，Shift 加 Enter 换行；建议列表可用上下方向键选择、Tab 补全，Escape 关闭。行首 \`# 内容\` 或 \`#记住：内容\` 会在消息照常发送后打开记忆审阅；代码围栏内不触发，写 \`\#\` 可表示普通文本。选中文字后按 Alt 加 Shift 加 A，可将选中文字放入消息草稿。`)}</span>
    {showShortcutHints && <div className="mt-1 flex items-center gap-2 text-[10.5px] text-fg-3" aria-label={t("快捷键提示")}>{t(`Enter 发送 · Shift+Enter 换行 · Ctrl+P 切换模型 · Ctrl+Shift+S 暂存 · Ctrl+Alt+Space 显示组合键提示 · ? 或 /keymap 查看快捷键 ${vimEnabled && <span role="status" aria-label={`Vim ${t(vimMode === 'normal' ? '普通模式' : vimMode === 'visual' ? '可视模式' : '插入模式', readLocale())}`} className="rounded bg-brand-soft px-1.5 py-0.5 font-mono text-brand">VIM {t(vimMode === 'normal' ? '普通模式' : vimMode === 'visual' ? '可视模式' : '插入模式', readLocale())}</span>}`)}</div>}
    <span id={`${textareaId}-screen-reader-help`} className={screenReaderMode ? 'sr-only' : 'hidden'}>{t(`屏幕阅读增强已开启。建议列表打开时焦点保留在消息输入框；使用上下方向键浏览，当前项和运行提示会自动播报，Enter 选择，Escape 关闭。`)}</span>
    <span id={`${textareaId}-status`} role={screenReaderMode ? undefined : 'status'} aria-live={screenReaderMode ? undefined : 'polite'}
      aria-atomic={screenReaderMode ? undefined : 'true'} aria-hidden={screenReaderMode || undefined}
      className={enhanceStatus ? 'mt-1 block text-[11.5px] text-fg-3' : 'sr-only'}>{enhanceStatus}</span>
    {skillCallPreview.length > 0 && <div role="status" aria-label={t("技能调用预览")} className="mt-2 flex flex-wrap items-center gap-1.5 rounded-lg bg-brand-soft/50 px-2.5 py-1.5 text-[11.5px] text-fg-2">
      <Sparkles size={13} className="shrink-0 text-brand" />
      <span className="shrink-0 font-medium">{t(`本条消息将调用（仅本轮）：`)}</span>
      {skillCallPreview.map((skill) => <span key={skill.name} title={`${skill.description} · ${skill.source}`} className="max-w-[320px] truncate rounded bg-surface px-1.5 py-0.5">
        <b className="font-mono">${skill.name}</b>{skill.description ? ` · ${skill.description}` : ''}
      </span>)}
    </div>}
    {screenReaderMode && <>
      <span role="status" aria-live="polite" aria-atomic="true" className="sr-only">{screenReaderModeNotice}</span>
      <span role="status" aria-live="polite" aria-atomic="true" className="sr-only">{hint}</span>
      <span role="status" aria-live="polite" aria-atomic="true" className="sr-only">{enhanceStatus}</span>
      <span role="status" aria-live="polite" aria-atomic="true" className="sr-only">{suggestionAnnouncement}</span>
    </>}
    {props.pluginContext?.text && <div className="mt-2.5 flex items-center gap-2 rounded-lg bg-sunken px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="shrink-0 rounded bg-surface px-1.5 py-0.5 font-medium text-fg-2">{t(`插件上下文`)}</span>
      <span className="min-w-0 flex-1 truncate" title={props.pluginContext.text}>{props.pluginContext.plugin || t("插件页面")}{props.pluginContext.surface ? ` / ${props.pluginContext.surface}` : ''}</span>
      <button type="button" aria-label={t("移除插件上下文")} onClick={props.onClearPluginContext} className="shrink-0 rounded px-1.5 py-0.5 hover:bg-hover">{t(`移除`)}</button>
    </div>}
    {props.attachments.length > 0 && <div className="mt-2.5 flex flex-wrap gap-2" aria-label={t("待发送图片")}>
      {props.attachments.map((image, index) => <div key={`${index}-${image.length}:${image.length > 72 ? `${image.slice(24, 56)}…${image.slice(-24)}` : image}`} className="relative size-14">
        <button type="button" aria-label={t(`预览图片 ${index + 1}`)} onClick={(event) => openAttachmentPreview(index, event.currentTarget)} className="size-full cursor-zoom-in rounded-lg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
          <img src={image} alt={t(`待发送图片 ${index + 1}`)} className="size-full rounded-lg object-cover shadow-[0_0_0_1px_var(--line)]" />
        </button>
        <button type="button" aria-label={t(`移除图片 ${index + 1}`)} onClick={() => props.onRemoveAttachment(index)}
          className="absolute -top-1.5 -right-1.5 grid size-5 place-items-center rounded-full bg-fg text-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={12} /></button>
      </div>)}
    </div>}
    {props.mentions && <ComposerDraftMentions mentions={props.mentions} onRemove={props.onRemoveMention} />}
    {props.files && props.files.length > 0 && <div className="mt-2.5 flex flex-wrap gap-2" aria-label={t("待发送文件")}>
      {props.files.map((file, index) => <span key={`${index}-${file.name}`} className="inline-flex max-w-[240px] items-center gap-1.5 rounded-lg bg-sunken py-1 pr-1 pl-2 text-[12.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]">
        <FileIcon size={13} className="shrink-0 text-fg-3" /><span className="min-w-0 truncate" title={file.name}>{file.name}</span>
        <span className="shrink-0 tabular-nums text-[11px] text-fg-3">{file.size >= 1024 * 1024 ? `${(file.size / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(file.size / 1024))} KB`}</span>
        <button type="button" aria-label={t(`移除 ${file.name}`)} onClick={() => props.onRemoveFile?.(index)} className="grid size-5 place-items-center rounded-md hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={12} /></button>
      </span>)}
    </div>}
    <ComposerAttachmentStatus progress={props.attachmentProgress} items={props.attachmentItems}
      failedCount={props.failedAttachmentCount} failedAttachments={props.failedAttachments}
      onCancel={props.onCancelAttachmentUpload} onRetry={props.onRetryFailedAttachments}
      onRetryAttachment={props.onRetryAttachment} onCancelAttachment={props.onCancelAttachment}
      onRetryItem={props.onRetryAttachmentItem} onCancelItem={props.onCancelAttachmentItem} />
    <input ref={fileRef} hidden type="file" multiple onChange={(event) => { props.onPickImages(event.target.files); event.currentTarget.value = ''; }} />

    <div className={cn('@container flex items-center gap-2', hero ? 'mt-3' : 'mt-2')}>
      <div className="flex min-w-0 flex-1 items-center gap-1.5">
      <Tip label={t("添加图片或文件，也可以直接粘贴、拖进来")}>
        <Menu>
        <MenuTrigger asChild>
        <button type="button" aria-label={t("添加附件或目标")} title={t("添加附件或目标")}
          className="pressable grid size-8 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
          {props.attachments.length ? <ImagePlus size={16} className="shrink-0" /> : <Paperclip size={16} className="shrink-0" />}
        </button>
        </MenuTrigger>
        <MenuContent align="start" side="top">
          <MenuLabel>{t(`添加到消息`)}</MenuLabel>
          {ideConnected && <MenuItem onSelect={() => void attachIdeContext()}><Code2 size={15} />{t("附加 VS Code 当前选区/文件")}</MenuItem>}
          <MenuItem onSelect={() => fileRef.current?.click()}><Paperclip size={15} />{t("附件")}</MenuItem>
          <MenuItem disabled={!props.onListCaptureWindows} onSelect={() => { void props.onListCaptureWindows?.().then((items) => { setCaptureWindows(items); setWindowPickerOpen(true); }).catch(() => setCaptureWindows([])); }}><Camera size={15} />{t("截取活动窗口…")}</MenuItem>
          <MenuItem disabled={!props.recentScreenshots?.length} onSelect={() => { setSelectedRecentIds([]); setRecentPickerOpen(true); }}><ImagePlus size={15} />{t("最近截图…")}</MenuItem>
          <MenuItem disabled={!props.value.trim()} onSelect={saveStash}><Save size={15} />{t("暂存当前输入")}</MenuItem>
          <MenuItem onSelect={() => { setStashes(readStash()); setStashOpen(true); }}><Save size={15} />{t("查看输入暂存")}</MenuItem>
          {props.onExternalEditor && <MenuItem onSelect={props.onExternalEditor}><ExternalLink size={15} />{t("用外部编辑器撰写")}</MenuItem>}
          <MenuItem onSelect={() => props.onChange(`${props.value}${props.value && !props.value.endsWith(' ') ? ' ' : ''}/goal `)}><Sparkles size={15} />{t("目标命令")}</MenuItem>
          {props.onEnhancePrompt && <MenuItem disabled={!props.value.trim() || enhancing} onSelect={() => void enhancePrompt()}><Sparkles size={15} />{enhancing ? t("正在增强提示词…") : t("增强提示词")}</MenuItem>}
          {props.onRefineLastAnswer && <MenuItem disabled={enhancing} onSelect={() => void refineLastAnswer()}><Sparkles size={15} />{enhancing ? t("正在精修…") : t("精修上一条回答")}</MenuItem>}
          <MenuSeparator />
          <MenuItem checked={enterToSend} onSelect={() => {
            let base: string | null = null;
            try { base = localStorage.getItem(ENTER_TO_SEND_KEY); } catch { /* preference storage unavailable */ }
            const next = !enterToSend;
            setEnterToSend(next);
            if (!publishDesktopPreference(ENTER_TO_SEND_KEY, base, String(next))) setEnterToSend(readEnterToSend());
          }}>{t("Enter 发送")}</MenuItem>
          <MenuItem checked={screenReaderMode} onSelect={toggleScreenReaderMode}><Accessibility size={15} />{t("屏幕阅读增强")}</MenuItem>
          <MenuItem onSelect={() => onShortcutHelpOpenChange(true)}><Keyboard size={15} />{t("快捷键帮助")}</MenuItem>
        </MenuContent>
        </Menu>
      </Tip>
      {/* Narrow composers (split view, wide task panel): lower-priority controls move
          into the overflow menu instead of scrolling away. Pinned controls never hide. */}
      {toolItems.length > 0 && <div ref={toolsRef} className="flex min-w-0 shrink items-center gap-1.5 overflow-hidden">
        {renderedToolItems.map((item) => (
          <div key={item.id} ref={(element) => {
            if (element) toolItemRefs.current.set(item.id, element);
            else toolItemRefs.current.delete(item.id);
          }} className="flex shrink-0 items-center" data-composer-tool-id={item.id}>{item.node}</div>
        ))}
        {hiddenToolItems.length > 0 && <div ref={toolOverflowRef} className="relative flex shrink-0 items-center">
          <button type="button" aria-label={t("更多工具")} title={t("更多工具")} aria-haspopup="menu" aria-expanded={toolOverflowOpen}
            onClick={() => setToolOverflowOpen((open) => !open)}
            className={cn('pressable grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand', toolOverflowOpen && 'bg-selected text-fg')}>
            <Ellipsis size={16} />
          </button>
          {toolOverflowOpen && <div role="menu" aria-label={t("更多工具")}
            className="pop anim-pop absolute bottom-[calc(100%+8px)] left-0 z-40 flex w-[min(320px,80vw)] flex-col gap-1 overflow-auto rounded-xl p-1.5">
            {hiddenToolItems.map((item) => (
              <div key={item.id} role="menuitem" aria-label={item.label} className="flex min-w-0 items-center gap-1.5 rounded-lg px-1 py-1 hover:bg-hover">
                {item.node}
              </div>
            ))}
          </div>}
        </div>}
      </div>}

      {props.contextUsage && <ContextUsageControl context={props.contextUsage} files={props.contextFiles} />}

      {props.modes && <div role="radiogroup" aria-label={t("任务类型")} className="flex shrink-0 gap-0.5 rounded-lg bg-sunken p-0.5 shadow-[inset_0_0_0_1px_var(--line)]">
        {props.modes.options.map(({ id, label, icon: Icon }) => {
          const on = props.modes!.value === id;
          return <button key={id} type="button" role="radio" aria-checked={on} aria-label={label} title={label} onClick={() => props.modes!.onChange(id)}
            className={cn('pressable inline-flex h-7 items-center gap-1.5 whitespace-nowrap rounded-lg px-2.5 text-[12.5px]',
              on ? 'raised text-fg' : 'text-fg-2 hover:text-fg')}>
            {/* Labels give way to icons when the toolbar gets crowded. */}
            <Icon size={14} className="shrink-0" /><span className="hidden @[860px]:inline">{label}</span>
          </button>;
        })}
      </div>}

      {ideConnected && <span className="shrink-0 text-[12px] text-brand" title={t("VS Code 已连接")}>{t(`已连接 VS Code`)}</span>}
      {prStatus && <button type="button" className="shrink-0 text-[12px] text-fg-2 hover:text-brand"
        title={`${prStatus.title ?? ''} ${prStatus.reviewDecision ?? ''}；点击切换自动修复`.trim()}
        onClick={() => void api(backend.apiBaseUrl, `/api/conversations/${encodeURIComponent(props.contextKey ?? '')}/pr`, { method: 'PATCH', json: { auto_fix: !prStatus.autoFix } })
          .then(() => setPrStatus((current) => current ? { ...current, autoFix: !current.autoFix } : current)).catch(() => undefined)}>{t(`
 PR #${prStatus.number ?? '?'} · ${prStatus.conflict ? t("有冲突") : prStatus.failed ? t(`${prStatus.failed} 项 CI 失败`) : prStatus.state ?? t("已关联")} · 自动修复${prStatus.autoFix ? '开' : '关'}
 `)}</button>}
      {busyActive && <span className="shrink-0 text-[12px] text-fg-3" title={t("通知会延后汇总")}>{t(`忙碌中`)}</span>}
      {hint && <span role={screenReaderMode ? undefined : 'status'} aria-live={screenReaderMode ? undefined : 'polite'}
        aria-atomic={screenReaderMode ? undefined : 'true'} title={hint} className={cn('min-w-0 truncate text-[12.5px]', props.listening ? 'text-brand' : 'text-fg-3')}>{hint}</span>}
      <span className="flex-1" />
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
      <ExpertModeToggle apiBaseUrl={backend.apiBaseUrl} />
      <ModelEffortMenu models={props.models} model={props.model} onSelectModel={props.onSelectModel} onManageModels={props.onManageModels}
        disabled={!props.models.length} reasoningEffort={props.reasoningEffort}
        onSelectReasoningEffort={props.onSelectReasoningEffort} reasoningEfforts={props.reasoningEfforts} />

      {props.onAttachDrawing && <WhiteboardLauncher key={props.contextKey} contextKey={props.contextKey}
        onAttachImage={(dataUrl) => props.onAttachDrawing?.(dataUrl) ?? false} />}
      <Tip label={props.speechInputMode === 'hold' ? '按住说话，松开结束识别' : props.listening ? '停止语音输入' : '语音输入'}>
        <button type="button" aria-label={props.speechInputMode === 'hold' ? '按住说话' : props.listening ? '停止语音输入' : '开始语音输入'} aria-pressed={props.listening}
          onClick={props.speechInputMode === 'hold' ? undefined : props.onToggleMic}
          onPointerDown={props.speechInputMode === 'hold' ? (event) => { event.preventDefault(); heldMicPointer.current = true; event.currentTarget.setPointerCapture(event.pointerId); props.onStartMic?.(); } : undefined}
          onPointerUp={props.speechInputMode === 'hold' ? () => { if (heldMicPointer.current) { heldMicPointer.current = false; props.onStopMic?.(); } } : undefined}
          onPointerCancel={props.speechInputMode === 'hold' ? () => { if (heldMicPointer.current) { heldMicPointer.current = false; props.onStopMic?.(); } } : undefined}
          className={cn('pressable grid size-8 shrink-0 place-items-center rounded-lg',
            props.listening ? 'bg-brand text-on-primary' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
          <Mic size={16} className="shrink-0" />
        </button>
      </Tip>
      <Tip label={t("查看快捷键帮助")}>
        <button ref={shortcutHelpButtonRef} type="button" aria-label={t("快捷键帮助")} title={t("快捷键帮助")} onClick={() => onShortcutHelpOpenChange(true)}
          className="pressable grid size-8 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
          <CircleHelp size={16} className="shrink-0" aria-hidden />
        </button>
      </Tip>
      <button type="submit" aria-label={t("发送消息")} title={attachmentBlocked ? '请等待附件处理完成，或先重试/移除失败附件' : undefined} disabled={!canSend}
        onMouseDown={(event) => event.preventDefault()}
        className="primary-fill pressable grid size-8 shrink-0 place-items-center rounded-lg hover:brightness-110 disabled:opacity-25">
        <ArrowUp size={16} strokeWidth={2.3} className="shrink-0" />
      </button>
      </div>
    </div>
    {previewIndex !== null && props.attachments[previewIndex] && <div role="dialog" aria-modal="true" aria-label={t(`图片预览 ${previewIndex + 1} / ${props.attachments.length}`)}
      onClick={(event) => { if (event.target === event.currentTarget) closeAttachmentPreview(); }}
      className="fixed inset-0 z-[100] grid place-items-center bg-black/80 p-5 backdrop-blur-sm">
      <button ref={previewCloseRef} type="button" aria-label={t("关闭图片预览")} onClick={closeAttachmentPreview}
        className="absolute top-4 right-4 grid size-10 place-items-center rounded-full bg-black/50 text-white hover:bg-black/70 focus-visible:outline focus-visible:outline-2 focus-visible:outline-white"><X size={21} /></button>
      {props.attachments.length > 1 && <button type="button" aria-label={t("上一张图片")} onClick={() => setPreviewIndex((index) => index === null ? null : (index - 1 + props.attachments.length) % props.attachments.length)}
        className="absolute left-4 grid size-11 place-items-center rounded-full bg-black/50 text-white hover:bg-black/70"><ArrowLeft size={22} /></button>}
      <img src={props.attachments[previewIndex]} alt={t(`待发送图片 ${previewIndex + 1}`)} className="max-h-[88vh] max-w-[90vw] rounded-xl object-contain shadow-2xl" />
      {props.attachments.length > 1 && <button type="button" aria-label={t("下一张图片")} onClick={() => setPreviewIndex((index) => index === null ? null : (index + 1) % props.attachments.length)}
        className="absolute right-4 grid size-11 place-items-center rounded-full bg-black/50 text-white hover:bg-black/70"><ArrowRight size={22} /></button>}
      <span className="absolute bottom-4 rounded-full bg-black/50 px-3 py-1 text-[12px] tabular-nums text-white">{previewIndex + 1} / {props.attachments.length}</span>
    </div>}
    <Dialog open={shellConfirmation !== null} onOpenChange={(open) => { if (!open) setShellConfirmation(null); }} label={t("确认在终端运行命令")}
      className="w-[min(520px,calc(100vw-32px))] bg-panel p-5 shadow-xl">
      <h2 className="m-0 text-[16px] font-semibold text-fg">{t(`在终端运行这条命令？`)}</h2>
      <p className="mb-3 mt-1.5 text-[13px] text-fg-2">{t(`确认后会在当前会话工作目录的终端执行，不会发送给 Atlas。`)}</p>
      <pre className="max-h-48 scroll-contain overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-sunken p-3 text-[12.5px] text-fg">{shellConfirmation}</pre>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={() => setShellConfirmation(null)} className="rounded-lg px-3 py-2 text-[13px] text-fg-2 hover:bg-hover">{t(`取消`)}</button>
        <button type="button" onClick={() => { setShellConfirmation(null); submit(undefined, true); }} className="rounded-lg bg-brand px-3 py-2 text-[13px] font-medium text-white hover:brightness-110">{t(`运行命令`)}</button>
      </div>
    </Dialog>
    <Dialog open={rewritePreview !== null} onOpenChange={(open) => { if (!open) setRewritePreview(null); }} label={t("预览改写内容")}
      className="max-h-[84vh] w-[min(720px,94vw)] scroll-contain overflow-auto bg-panel p-5 shadow-xl">
      <div className="flex items-center gap-2"><h2 className="m-0 flex-1 text-[16px] font-semibold text-heading">{rewritePreview?.mode === 'answer' ? t("精修上一条回答") : t("增强提示词")}</h2><button type="button" aria-label={t("关闭改写预览")} className="rounded p-1 text-fg-3 hover:bg-hover" onClick={() => setRewritePreview(null)}><X size={16} /></button></div>
      <p className="mb-2 mt-1 text-[12px] text-fg-3">{t(`检查改写结果；你可以先编辑，再决定放入草稿的方式。`)}</p>
      <textarea aria-label={t("改写预览")} value={rewritePreview?.text ?? ''} onChange={(event) => setRewritePreview((current) => current ? { ...current, text: event.target.value } : current)}
        className="min-h-56 w-full resize-y rounded-xl border border-line bg-sunken p-3 text-[13px] leading-6 text-fg outline-none focus-visible:border-brand" />
      <div className="mt-3 flex flex-wrap justify-end gap-2"><button type="button" onClick={() => setRewritePreview(null)} className="rounded-lg px-3 py-2 text-[12px] text-fg-2 hover:bg-hover">{t(`取消`)}</button><button type="button" onClick={() => applyRewrite(false)} className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg-2 hover:bg-hover">{t(`替换输入框草稿`)}</button><button type="button" onClick={() => applyRewrite(true)} className="rounded-lg bg-brand px-3 py-2 text-[12px] text-white">{t(`追加到输入框草稿`)}</button></div>
    </Dialog>
    <Dialog open={shortcutHelpOpen} onOpenChange={onShortcutHelpOpenChange} label={t("快捷键帮助")}
      className="max-h-[82vh] w-[min(560px,92vw)] scroll-contain overflow-auto bg-panel p-4 shadow-xl">
      <div className="mb-3 flex items-center gap-2">
        <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`输入区快捷键`)}</h2>
        <span className="flex-1" />
        <button ref={shortcutHelpCloseRef} type="button" aria-label={t("关闭快捷键帮助")} onClick={() => onShortcutHelpOpenChange(false)}
          className="grid size-8 place-items-center rounded-lg hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={16} /></button>
      </div>
      <p className="mb-3 text-[12.5px] leading-relaxed text-fg-3">{t(`按 Tab 聚焦“快捷键帮助”并按 Enter 或空格打开；在此弹层中按 Escape 关闭。`)}</p>
      <dl className="m-0 grid grid-cols-[130px_minmax(0,1fr)] gap-x-3 text-[12.5px]">
        {shortcutRows.map(({ keys, description }) => <div key={keys} className="contents">
          <dt className="border-t border-line py-2 font-mono text-fg"><kbd>{keys}</kbd></dt>
          <dd className="m-0 border-t border-line py-2 leading-relaxed text-fg-2">{description}</dd>
        </div>)}
      </dl>
    </Dialog>
    <Dialog open={stashOpen} onOpenChange={setStashOpen} label={t("输入暂存")} className="max-h-[82vh] w-[min(620px,92vw)] scroll-contain overflow-auto bg-panel p-5 shadow-xl">
      <div className="flex items-center"><h2 className="m-0 flex-1 text-[16px] font-semibold text-heading">{t(`输入暂存`)}</h2><button type="button" className="rounded p-1 text-fg-3 hover:bg-hover" aria-label={t("关闭")} onClick={() => setStashOpen(false)}><X size={16} /></button></div>
      <p className="mt-1 text-[12px] text-fg-3">{t(`只保存在本机，按会话分别记录。`)}</p>
      <div className="mt-3 space-y-2">{stashes.map((item) => <div key={item.id} className="rounded-xl border border-edge bg-sunken p-3">
        <div className="flex items-center gap-2"><span className="flex-1 text-[11px] text-fg-3">{new Date(item.createdAt).toLocaleString()}</span><button type="button" className="rounded px-2 py-1 text-[11px] text-brand hover:bg-hover" onClick={() => restoreStash(item.id)}>{t(`取回`)}</button><button type="button" aria-label={t("删除暂存")} className="rounded p-1 text-fg-3 hover:bg-hover" onClick={() => deleteStash(item.id)}><X size={13} /></button></div>
        <pre className="scroll-contain m-0 mt-2 max-h-28 overflow-auto whitespace-pre-wrap text-[12px] text-fg-2">{item.text}</pre>
      </div>)}{!stashes.length && <p className="rounded-xl bg-sunken p-4 text-[12px] text-fg-3">{t(`此会话还没有暂存输入。`)}</p>}</div>
    </Dialog>
    <Dialog open={windowPickerOpen} onOpenChange={setWindowPickerOpen} label={t("选择要截取的窗口")} className="max-h-[84vh] w-[min(760px,94vw)] scroll-contain overflow-auto bg-panel p-5 shadow-xl">
      <div className="flex items-center"><h2 className="m-0 flex-1 text-[16px] font-semibold text-heading">{t(`选择活动窗口`)}</h2><button type="button" aria-label={t("关闭窗口选择")} className="rounded p-1 text-fg-3 hover:bg-hover" onClick={() => setWindowPickerOpen(false)}><X size={16} /></button></div>
      <p className="mt-1 text-[12px] text-fg-3">{t(`截图将添加到当前会话草稿。窗口关闭后需要重新选择。`)}</p>
      {captureWindows.length ? <div className="mt-4 grid grid-cols-2 gap-3">{captureWindows.map((item) => <button key={item.id} type="button" className="overflow-hidden rounded-xl border border-edge bg-sunken text-left hover:border-brand" onClick={() => { setWindowPickerOpen(false); void props.onCaptureWindow?.(item.id); }}><img src={item.thumbnail} alt="" width={320} height={180} className="aspect-video w-full object-cover" /><span className="block truncate px-3 py-2 text-[12px] text-fg">{item.title}</span></button>)}</div> : <p className="py-8 text-center text-[13px] text-fg-3">{t(`没有可截取的窗口，或系统未提供窗口画面。`)}</p>}
    </Dialog>
    <Dialog open={recentPickerOpen} onOpenChange={setRecentPickerOpen} label={t("最近截图")} className="max-h-[84vh] w-[min(760px,94vw)] scroll-contain overflow-auto bg-panel p-5 shadow-xl">
      <div className="flex items-center"><h2 className="m-0 flex-1 text-[16px] font-semibold text-heading">{t(`最近截图`)}</h2><button type="button" aria-label={t("关闭最近截图")} className="rounded p-1 text-fg-3 hover:bg-hover" onClick={() => setRecentPickerOpen(false)}><X size={16} /></button></div>
      <p className="mt-1 text-[12px] text-fg-3">{t(`最多保留最近 8 张，仅在本次 Atlas 运行期间存在。点击图片可加入本轮附件。`)}</p>
      <div className="mt-4 grid grid-cols-2 gap-3">{(props.recentScreenshots ?? []).map((item) => { const selected = selectedRecentIds.includes(item.id); return <div key={item.id} className={`overflow-hidden rounded-xl border bg-sunken ${selected ? 'border-brand' : 'border-edge'}`}><button type="button" aria-pressed={selected} className="block w-full text-left" onClick={() => setSelectedRecentIds((ids) => selected ? ids.filter((id) => id !== item.id) : [...ids, item.id])}><img src={item.dataUrl} alt={item.title} width={320} height={180} className="aspect-video w-full object-cover" /><span className="block truncate px-3 pt-2 text-[12px] text-fg">{selected ? t("✓ 已选择 · ") : ''}{item.title}</span><span className="block px-3 pb-2 text-[11.5px] text-fg-3">{new Date(item.capturedAt).toLocaleString()}</span></button><button type="button" className="mb-2 ml-2 inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] text-fg-3 hover:bg-hover" onClick={() => { props.onDeleteRecentScreenshot?.(item.id); setSelectedRecentIds((ids) => ids.filter((id) => id !== item.id)); }}><Trash2 size={12} />{t("删除缓存")}</button></div>; })}</div>
      {!props.recentScreenshots?.length && <p className="py-8 text-center text-[13px] text-fg-3">{t(`还没有最近截图。`)}</p>}
      <div className="mt-4 flex justify-end gap-2"><button type="button" onClick={() => setRecentPickerOpen(false)} className="rounded-lg px-3 py-2 text-[12px] text-fg-3 hover:bg-hover">{t(`取消`)}</button><button type="button" disabled={!selectedRecentIds.length} onClick={() => { props.onPickRecentScreenshots?.((props.recentScreenshots ?? []).filter((item) => selectedRecentIds.includes(item.id))); setRecentPickerOpen(false); }} className="rounded-lg bg-brand px-3 py-2 text-[12px] text-white disabled:opacity-50">{t(`添加所选（${selectedRecentIds.length}）`)}</button></div>
    </Dialog>
  </form>;
}
