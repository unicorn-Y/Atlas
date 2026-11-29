import type { ConversationMessage, RunFile } from '@atlas/backend-adapter';
import type { MentionItem } from '../components/Composer';
import { messageText } from '../components/media/SentMediaGallery';

/**
 * What the composer needs to resume editing one historical user message.
 * The file shape mirrors App state: staged files keep their byte size so the
 * composer's 10 MB / 20 MB gates can be re-applied before resending.
 */
export interface ComposerEditState {
  text: string;
  attachments: string[];
  files: Array<RunFile & { size: number }>;
  mentions: MentionItem[];
}

/** Raw composer state sent with run.start so a later edit can restore it. */
export interface ComposerContextInput {
  text: string;
  mentions: MentionItem[];
}

interface StoredAttachmentDescriptor {
  digest?: string;
  mime?: string;
  size?: number;
}

interface StoredFileDescriptor extends StoredAttachmentDescriptor {
  name?: string;
}

interface StoredComposerContext {
  text?: string;
  mentions?: unknown;
  attachments?: StoredAttachmentDescriptor[];
  files?: StoredFileDescriptor[];
  refs?: { files?: unknown; conversations?: unknown; quotes?: unknown };
}

const ATTACHMENT_REF = /^atlas-attachment:\/\/([0-9a-f]{64})$/i;
const IMAGE_MIME = /^image\//i;

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function firstString(...values: unknown[]): string {
  for (const value of values) if (typeof value === 'string' && value.trim()) return value.trim();
  return '';
}

function base64FromBytes(bytes: Uint8Array): string {
  let binary = '';
  const chunk = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunk) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
  }
  return btoa(binary);
}

function dataUrlFor(mime: string, bytes: Uint8Array): string {
  return `data:${mime || 'application/octet-stream'};base64,${base64FromBytes(bytes)}`;
}

async function fetchDurableAttachment(apiBaseUrl: string, digest: string): Promise<Uint8Array> {
  const base = (apiBaseUrl || 'http://127.0.0.1:8765').replace(/\/+$/, '');
  const response = await fetch(`${base}/api/attachments/${digest}`);
  if (!response.ok) throw new Error(`attachment ${digest} is unavailable`);
  return new Uint8Array(await response.arrayBuffer());
}

function attachmentMime(record: Record<string, unknown> | null): string {
  return firstString(
    record?.mime, record?.mime_type, record?.media_type,
    asRecord(record?.image_url)?.media_type,
    asRecord(record?.image_url)?.mime_type,
    asRecord(record?.file_data)?.media_type,
    asRecord(record?.file_data)?.mime_type,
    asRecord(record?.file)?.media_type,
    asRecord(record?.file)?.mime_type,
    asRecord(record?.source)?.media_type,
  );
}

function attachmentUrl(record: Record<string, unknown> | null): string {
  if (!record) return '';
  for (const key of ['url', 'data_url', 'dataUrl', 'data']) {
    const candidate = record[key];
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
  }
  for (const key of ['image_url', 'video_url', 'file', 'file_data', 'source']) {
    const nested = asRecord(record[key]);
    const candidate = nested && attachmentUrl(nested);
    if (candidate) return candidate;
  }
  return '';
}

function attachmentName(record: Record<string, unknown> | null): string {
  return firstString(
    record?.name, record?.filename, record?.file_name,
    asRecord(record?.file_data)?.name,
    asRecord(record?.file_data)?.filename,
    asRecord(record?.file)?.name,
    asRecord(record?.file)?.filename,
    asRecord(record?.source)?.name,
  );
}

function attachmentSize(record: Record<string, unknown> | null): number | undefined {
  const candidates = [record?.size, record?.bytes, asRecord(record?.file_data)?.size, asRecord(record?.file)?.size];
  for (const value of candidates) {
    if (typeof value === 'number' && Number.isFinite(value) && value >= 0) return value;
  }
  return undefined;
}

function isMention(value: unknown): value is MentionItem {
  if (!value || typeof value !== 'object') return false;
  const row = value as Partial<MentionItem>;
  return ['file', 'conversation', 'resource', 'element', 'quote'].includes(String(row.kind))
    && typeof row.id === 'string' && typeof row.label === 'string';
}

function mentionsFromRefs(refs: StoredComposerContext['refs']): MentionItem[] {
  const result: MentionItem[] = [];
  const read = (value: unknown): string[] => Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : [];
  for (const id of read(refs?.files)) result.push({ kind: 'file', id, label: id });
  for (const id of read(refs?.conversations)) result.push({ kind: 'conversation', id, label: id });
  for (const id of read(refs?.quotes)) result.push({ kind: 'quote', id, label: id.slice(0, 12) });
  return result;
}

/** Extract image/file blocks from a stored multimodal message (legacy messages). */
function mediaBlocks(content: unknown): Array<{ kind: 'image' | 'file'; url: string; mime: string; name?: string; size?: number }> {
  if (!Array.isArray(content)) return [];
  const result: Array<{ kind: 'image' | 'file'; url: string; mime: string; name?: string; size?: number }> = [];
  for (const block of content) {
    const record = asRecord(block);
    if (!record) continue;
    const type = String(record.type || '').trim().toLowerCase();
    const kind = type === 'image_url' || type === 'input_image' ? 'image'
      : type === 'input_file' || type === 'file' ? 'file'
        : null;
    if (!kind) continue;
    const url = attachmentUrl(record);
    if (!url) continue;
    const mime = attachmentMime(record);
    const name = attachmentName(record);
    const size = attachmentSize(record);
    result.push({ kind, url, mime, ...(name ? { name } : {}), ...(size !== undefined ? { size } : {}) });
  }
  return result;
}

async function durableUrl(apiBaseUrl: string, url: string, mime: string): Promise<{ url: string; mime: string; bytes: Uint8Array } | null> {
  const match = ATTACHMENT_REF.exec(url);
  if (!match) {
    if (/^data:/i.test(url)) {
      const encoded = url.slice(url.indexOf(',') + 1);
      let bytes = new Uint8Array();
      if (/;base64,/i.test(url)) {
        try {
          const binary = atob(encoded);
          bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
        } catch { bytes = new Uint8Array(); }
      }
      return { url, mime: mime || /^data:([^;,]+)/i.exec(url)?.[1] || '', bytes };
    }
    if (/^blob:/i.test(url)) return { url, mime, bytes: new Uint8Array() };
    return null;
  }
  const bytes = await fetchDurableAttachment(apiBaseUrl, match[1].toLowerCase());
  return { url: dataUrlFor(mime, bytes), mime, bytes };
}

/**
 * Rebuild the composer state for a historical user message. New messages carry
 * `metadata.composer_context` (raw text, mention chips, file names and
 * content-addressed bytes); older messages fall back to their multimodal
 * content blocks. Unavailable attachments are skipped rather than blocking the
 * text edit, matching the composer's existing "read failure, can retry" bias.
 */
export async function composerEditStateFromMessage(
  message: ConversationMessage, apiBaseUrl: string,
): Promise<ComposerEditState> {
  const metadata = asRecord(message.metadata);
  const stored = asRecord(metadata?.composer_context) as StoredComposerContext | null;
  const text = typeof stored?.text === 'string' ? stored.text : messageText(message.content);
  const storedMentions = Array.isArray(stored?.mentions) ? (stored!.mentions as unknown[]).filter(isMention) : null;
  const mentions = storedMentions ?? mentionsFromRefs(stored?.refs);
  const attachments: string[] = [];
  const files: Array<RunFile & { size: number }> = [];

  const storedImages = Array.isArray(stored?.attachments) ? (stored!.attachments as StoredAttachmentDescriptor[]) : null;
  if (storedImages?.some((descriptor) => IMAGE_MIME.test(String(descriptor.mime || '')))) {
    for (const descriptor of storedImages.slice(0, 4)) {
      const mime = String(descriptor.mime || '');
      if (!IMAGE_MIME.test(mime) || !descriptor.digest) continue;
      try {
        const bytes = await fetchDurableAttachment(apiBaseUrl, descriptor.digest);
        attachments.push(dataUrlFor(mime, bytes));
      } catch { /* one missing attachment must not discard the rest */ }
    }
  } else {
    for (const block of mediaBlocks(message.content).filter((item) => item.kind === 'image').slice(0, 4)) {
      try {
        const resolved = await durableUrl(apiBaseUrl, block.url, block.mime);
        if (resolved) attachments.push(resolved.url);
      } catch { /* unavailable */ }
    }
  }

  for (const descriptor of storedImages ?? []) {
    const mime = String(descriptor.mime || '');
    if (IMAGE_MIME.test(mime) || !descriptor.digest) continue;
    try {
      const bytes = await fetchDurableAttachment(apiBaseUrl, descriptor.digest);
      files.push({
        name: `attachment-${files.length + 1}${mime === 'application/pdf' ? '.pdf' : ''}`,
        mime: mime || 'application/octet-stream',
        data_base64: base64FromBytes(bytes),
        size: typeof descriptor.size === 'number' ? descriptor.size : bytes.length,
      });
    } catch { /* unavailable */ }
  }

  const storedFiles = Array.isArray(stored?.files) ? (stored!.files as StoredFileDescriptor[]) : null;
  if (storedFiles?.length) {
    for (const descriptor of storedFiles) {
      if (!descriptor.digest) continue;
      try {
        const bytes = await fetchDurableAttachment(apiBaseUrl, descriptor.digest);
        files.push({
          name: descriptor.name || `attachment-${files.length + 1}`,
          mime: String(descriptor.mime || 'application/octet-stream'),
          data_base64: base64FromBytes(bytes),
          size: typeof descriptor.size === 'number' ? descriptor.size : bytes.length,
        });
      } catch { /* one missing file must not discard the rest */ }
    }
  } else {
    for (const block of mediaBlocks(message.content).filter((item) => item.kind === 'file')) {
      try {
        const resolved = await durableUrl(apiBaseUrl, block.url, block.mime);
        if (!resolved) continue;
        const bytes = resolved.bytes;
        files.push({
          name: block.name || `attachment-${files.length + 1}`,
          mime: block.mime || resolved.mime || 'application/octet-stream',
          data_base64: bytes.length ? base64FromBytes(bytes) : (resolved.url.split(',')[1] ?? ''),
          size: block.size ?? bytes.length,
        });
      } catch { /* unavailable */ }
    }
  }
  return { text, attachments, files, mentions };
}

/** Plain serializable form of the composer state for run.start metadata. */
export function composerContextInput(text: string, mentions: MentionItem[]): ComposerContextInput {
  return {
    text,
    mentions: mentions.map(({ kind, id, label, hint }) => ({
      kind, id, label, ...(hint ? { hint } : {}),
    })),
  };
}
