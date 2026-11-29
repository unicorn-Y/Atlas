/**
 * Composer edit-mode state.
 *
 * The composer keeps a stash of whatever the user was drafting before editing
 * a historical message. Submitting the edit reuses the full composer payload
 * (text, attachments, files, mentions) rather than truncate-and-resend text.
 */

export interface ComposerEditDraft {
  readonly text: string;
  readonly attachments: readonly string[];
  readonly files: readonly { name: string; mime: string; data_base64: string; size: number }[];
  readonly mentions: readonly { kind: string; id: string; label: string; hint?: string }[];
}

export interface ComposerEditTarget {
  readonly messageId: string;
  readonly originalText: string;
  /** Conversation-relative index used by the host to reject non-last edits. */
  readonly turnIndex?: number;
}

export interface ComposerEditSession {
  readonly target: ComposerEditTarget;
  /** Draft captured when edit mode started; restored on cancel. */
  readonly stash: ComposerEditDraft;
  readonly startedAt: number;
}

export const EMPTY_COMPOSER_DRAFT: ComposerEditDraft = { text: '', attachments: [], files: [], mentions: [] };

export function createComposerEditSession(
  target: ComposerEditTarget,
  stash: ComposerEditDraft = EMPTY_COMPOSER_DRAFT,
  startedAt = Date.now(),
): ComposerEditSession {
  return { target, stash: cloneDraft(stash), startedAt };
}

function cloneDraft(draft: ComposerEditDraft): ComposerEditDraft {
  return {
    text: draft.text,
    attachments: [...draft.attachments],
    files: draft.files.map((file) => ({ ...file })),
    mentions: draft.mentions.map((mention) => ({ ...mention })),
  };
}

/** Restore the pre-edit draft; the caller writes it back into composer state. */
export function cancelComposerEdit(session: ComposerEditSession): ComposerEditDraft {
  return cloneDraft(session.stash);
}

export function composerEditDirty(session: ComposerEditSession, draft: ComposerEditDraft): boolean {
  return draft.text !== session.target.originalText
    || draft.attachments.length > 0
    || draft.files.length > 0
    || draft.mentions.length > 0;
}

export interface ComposerEditSubmit {
  readonly messageId: string;
  readonly text: string;
  readonly attachments: readonly string[];
  readonly files: ComposerEditDraft['files'];
  readonly mentions: ComposerEditDraft['mentions'];
  readonly rewindFiles: boolean;
}

/**
 * Build the payload for `editMessage`. Text-only edits of an unchanged message
 * are rejected so an accidental save cannot truncate the conversation.
 */
export function buildComposerEditSubmit(
  session: ComposerEditSession,
  draft: ComposerEditDraft,
  options: { readonly rewindFiles?: boolean } = {},
): { ok: true; payload: ComposerEditSubmit } | { ok: false; error: string } {
  if (!draft.text.trim()) return { ok: false, error: '消息内容不能为空。' };
  if (!composerEditDirty(session, draft)) return { ok: false, error: '内容没有变化。' };
  return {
    ok: true,
    payload: {
      messageId: session.target.messageId,
      text: draft.text,
      attachments: [...draft.attachments],
      files: draft.files.map((file) => ({ ...file })),
      mentions: draft.mentions.map((mention) => ({ ...mention })),
      rewindFiles: options.rewindFiles === true,
    },
  };
}

/**
 * The last user message is the only one the backend can rewrite by truncating
 * the transcript. Queued messages are handled by the queue itself, so an
 * already-running/queued item must use the queue edit command instead.
 */
export function isEditableUserMessage(message: {
  readonly role?: string;
  readonly synthetic?: boolean;
  readonly display_kind?: string;
  readonly status?: string;
}, isLastUserMessage: boolean): boolean {
  if (message.role !== 'user') return false;
  if (message.synthetic) return false;
  if (message.display_kind === 'structured_component' || message.display_kind === 'auto_recap') return false;
  if (message.status && !['queued', 'done', 'completed', ''].includes(message.status)) return false;
  return isLastUserMessage;
}

/** Attachment/model/mode summary for the edit bar. */
export function composerEditSummary(draft: ComposerEditDraft): string {
  const parts: string[] = [];
  if (draft.attachments.length) parts.push(`${draft.attachments.length} 张图片`);
  if (draft.files.length) parts.push(`${draft.files.length} 个文件`);
  if (draft.mentions.length) parts.push(`${draft.mentions.length} 个引用`);
  return parts.join(' · ');
}
