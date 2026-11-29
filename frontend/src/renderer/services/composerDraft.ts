import { t } from './i18n';
import type { MentionItem } from '../components/Composer';

export interface ComposerDraft {
  text: string;
  mentions: MentionItem[];
  attachments: Array<{ id: string; name: string; mime: string; size: number; kind: 'image' | 'file' }>;
}

const WORKSPACE_KEY = 'atlas.conversations.draft-workspace';
const PROJECT_KEY = 'atlas.conversations.draft-project';
const HOST_KEY = 'atlas.conversations.draft-host';

/** Extra identity for a blank draft when two projects share one directory (or an alias points at it). */
export interface ComposerDraftScope {
  projectId?: string;
  /** Host/authority identity, e.g. the `user@host` part of an SSH workspace. */
  host?: string;
}

const workspaceFor = (storage: Partial<Pick<Storage, 'getItem'>>, workspace?: string): string => {
  if (workspace !== undefined) return workspace.trim();
  // The store persists this selection before App reads/writes the blank draft.
  // Keeping the fallback here avoids changing the existing owner/wiring.
  try { return storage.getItem?.(WORKSPACE_KEY)?.trim() ?? ''; } catch { return ''; }
};
const scopeFor = (storage: Partial<Pick<Storage, 'getItem'>>, scope?: ComposerDraftScope): Required<ComposerDraftScope> => {
  // An explicitly supplied scope is authoritative: `{}` means "no project/host",
  // not "read whatever project the app currently has selected".
  if (scope !== undefined) {
    return { projectId: scope.projectId?.trim() ?? '', host: scope.host?.trim() ?? '' };
  }
  try {
    return {
      projectId: storage.getItem?.(PROJECT_KEY)?.trim() ?? '',
      host: storage.getItem?.(HOST_KEY)?.trim() ?? '',
    };
  } catch { return { projectId: '', host: '' }; }
};
const keyFor = (conversationId: string, workspace = '', scope: Required<ComposerDraftScope> = { projectId: '', host: '' }) => {
  const id = conversationId || 'home';
  if (conversationId || !workspace) return `atlas.draft.v2.${id}`;
  // Project and host identity keep two projects that point at the same directory
  // (or the same path reached through two hosts) from sharing one blank draft.
  if (scope.projectId || scope.host) {
    const project = scope.projectId ? `project.${encodeURIComponent(scope.projectId)}` : '';
    const host = scope.host ? `host.${encodeURIComponent(scope.host)}` : '';
    return `atlas.draft.v4.workspace.${encodeURIComponent(workspace)}${project ? `.${project}` : ''}${host ? `.${host}` : ''}`;
  }
  return `atlas.draft.v3.workspace.${encodeURIComponent(workspace)}`;
};

export function readComposerDraft(storage: Pick<Storage, 'getItem'>, conversationId: string, workspace?: string, scope?: ComposerDraftScope): ComposerDraft {
  try {
    const resolvedWorkspace = workspaceFor(storage, workspace);
    const raw = storage.getItem(keyFor(conversationId, resolvedWorkspace, scopeFor(storage, scope)));
    if (raw) {
      const value: unknown = JSON.parse(raw);
      if (value && typeof value === 'object') {
        const row = value as Partial<ComposerDraft>;
        return {
          text: typeof row.text === 'string' ? row.text : '',
          mentions: Array.isArray(row.mentions) ? row.mentions.filter(isMention) : [],
          attachments: Array.isArray(row.attachments) ? row.attachments.filter(isAttachment) : [],
        };
      }
    }
    // Legacy unscoped blank drafts are only claimed when no workspace is
    // selected. This prevents a stale global draft leaking into another project.
    return { text: !conversationId && resolvedWorkspace ? '' : storage.getItem(`atlas.draft.${conversationId || 'home'}`) ?? '', mentions: [], attachments: [] };
  } catch { return { text: '', mentions: [], attachments: [] }; }
}

export function writeComposerDraft(storage: Pick<Storage, 'setItem' | 'removeItem'> & Partial<Pick<Storage, 'getItem'>>, conversationId: string, draft: ComposerDraft, workspace?: string, scope?: ComposerDraftScope): void {
  try {
    const resolvedWorkspace = workspaceFor(storage, workspace);
    const key = keyFor(conversationId, resolvedWorkspace, scopeFor(storage, scope));
    if (!draft.text && !draft.mentions.length && !draft.attachments.length) {
      storage.removeItem(key);
      if (conversationId || !resolvedWorkspace) storage.removeItem(`atlas.draft.${conversationId || 'home'}`);
    } else storage.setItem(key, JSON.stringify(draft));
  } catch { /* storage unavailable; attachment bytes remain staged in IndexedDB */ }
}

export function serializeMentionContext(text: string, mentions: MentionItem[]): string {
  // 引用消息由 quoted_message_ids 交给后端重读原文，不能再拼一份正文进提示词。
  const context = mentions.filter((item) => item.kind !== 'quote');
  if (!context.length) return text;
  const instruction: Record<Exclude<MentionItem['kind'], 'quote'>, (item: MentionItem) => string> = {
    file: (item) => `- 文件 ${item.label}（${item.id}）`,
    conversation: (item) => `- 请用 read_session 读取会话 ${item.id}（${item.label}）`,
    resource: (item) => `- MCP 资源 ${item.label}（${item.id}）`,
    element: (item) => `- 请根据 PPT 元素引用进行精确修改：${item.label}（文件/定位：${item.id}）`,
  };
  return t(`${text}\n\n引用上下文：\n${context.map((item) => instruction[item.kind as Exclude<MentionItem['kind'], 'quote'>](item)).join('\n')}`);
}

/** 消息引用芯片 → run.start 的 quoted_message_ids（去重、保持出现顺序）。 */
export function quotedMessageIds(mentions: MentionItem[]): string[] {
  const ids: string[] = [];
  for (const item of mentions) {
    if (item.kind !== 'quote' || !item.id || ids.includes(item.id)) continue;
    ids.push(item.id);
  }
  return ids;
}

function isMention(value: unknown): value is MentionItem {
  if (!value || typeof value !== 'object') return false;
  const row = value as Partial<MentionItem>;
  return ['file', 'conversation', 'resource', 'element', 'quote'].includes(String(row.kind)) && typeof row.id === 'string' && typeof row.label === 'string';
}

function isAttachment(value: unknown): value is ComposerDraft['attachments'][number] {
  if (!value || typeof value !== 'object') return false;
  const row = value as Partial<ComposerDraft['attachments'][number]>;
  return typeof row.id === 'string' && typeof row.name === 'string' && typeof row.mime === 'string'
    && typeof row.size === 'number' && (row.kind === 'image' || row.kind === 'file');
}
