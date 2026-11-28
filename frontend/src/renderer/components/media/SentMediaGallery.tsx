import { t } from '../../services/i18n';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronLeft, ChevronRight, FileText, Globe2, ImageOff, Loader2, Play, Video, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import { loadStagedAttachment } from '../../services/attachmentStaging';

export type SentMediaKind = 'image' | 'video' | 'pdf';

/** One media payload referenced by a stored user message. URLs are never rewritten or guessed. */
export interface SentMediaItem {
  id: string;
  kind: SentMediaKind;
  /** `data:`/`blob:` render directly; `atlas-attachment://` resolves from the Host API first, then local staging; everything else is a safe placeholder. */
  url: string;
  name?: string;
  mime?: string;
  /** Byte size recorded with a durable attachment ref, when present. */
  size?: number;
}

type MediaAsset =
  | { state: 'ready'; url: string; source: 'api' | 'staged' | 'inline' }
  | { state: 'pending' }
  | { state: 'unavailable'; reason: string };

/** Same default the desktop bridge and the floating surfaces use. */
const DEFAULT_API_BASE_URL = 'http://127.0.0.1:8765';

const VIDEO_EXTENSION = /\.(?:mp4|webm|mov|m4v|ogv)(?:$|[?#])/i;
const IMAGE_EXTENSION = /\.(?:png|jpe?g|gif|webp|avif|bmp|svg)(?:$|[?#])/i;
const VIDEO_TYPES = new Set(['video', 'video_url', 'input_video', 'movie']);
const IMAGE_TYPES = new Set(['image', 'image_url', 'input_image', 'photo']);
const PDF_MIME = 'application/pdf';

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function firstString(...values: unknown[]): string {
  for (const value of values) if (typeof value === 'string' && value.trim()) return value.trim();
  return '';
}

/**
 * Read a string field from an attachment block or one of its nested payload
 * objects (`image_url`, `video_url`, `file`, `file_data`, `source`). Durable
 * refs keep `media_type`/`name` inside the same object that replaced the URL.
 */
function nestedField(record: Record<string, unknown> | null, keys: readonly string[], depth = 0): string {
  if (!record || depth > 3) return '';
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  for (const key of ['image_url', 'video_url', 'file', 'file_data', 'source']) {
    const nested = asRecord(record[key]);
    if (nested) {
      const found = nestedField(nested, keys, depth + 1);
      if (found) return found;
    }
  }
  return '';
}

function nestedNumber(record: Record<string, unknown> | null, keys: readonly string[], depth = 0): number | undefined {
  if (!record || depth > 3) return undefined;
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'number' && Number.isFinite(value) && value >= 0) return value;
  }
  for (const key of ['image_url', 'video_url', 'file', 'file_data', 'source']) {
    const nested = asRecord(record[key]);
    if (nested) {
      const found = nestedNumber(nested, keys, depth + 1);
      if (found !== undefined) return found;
    }
  }
  return undefined;
}

/** MIME carried by a data URL, lower-cased; empty for anything else. */
function dataUrlMime(url: string): string {
  const match = /^data:([^;,]+)/i.exec(url);
  return match ? match[1].trim().toLowerCase() : '';
}

function mediaKind(mime: string, declaredType: string, url: string): SentMediaKind | null {
  const type = declaredType.trim().toLowerCase();
  const normalizedMime = mime.trim().toLowerCase();
  if (normalizedMime === PDF_MIME) return 'pdf';
  if (normalizedMime.startsWith('video/')) return 'video';
  if (normalizedMime.startsWith('image/')) return 'image';
  if (VIDEO_TYPES.has(type)) return 'video';
  if (IMAGE_TYPES.has(type)) return 'image';
  if (!normalizedMime && VIDEO_EXTENSION.test(url)) return 'video';
  if (!normalizedMime && IMAGE_EXTENSION.test(url)) return 'image';
  return null;
}

function nestedUrl(value: unknown, depth: number): string | null {
  if (typeof value === 'string') return value.trim() || null;
  const record = asRecord(value);
  if (!record || depth > 3) return null;
  for (const key of ['url', 'src', 'dataUrl', 'data_url', 'href']) {
    const candidate = firstString(record[key]);
    if (candidate) return candidate;
  }
  for (const key of ['image_url', 'video_url', 'file', 'file_data', 'source']) {
    const candidate = nestedUrl(record[key], depth + 1);
    if (candidate) return candidate;
  }
  return null;
}

function basename(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const name = value.split(/[\\/]/).filter(Boolean).at(-1)?.trim() ?? '';
  return name && name.length <= 80 ? name : undefined;
}

function mediaEntry(value: unknown): {
  kind: SentMediaKind; url: string; name?: string; mime?: string; size?: number;
} | null {
  const record = asRecord(value);
  const url = nestedUrl(record ?? value, 0);
  if (!url || /^(?:javascript|vbscript|data:text\/html)/i.test(url)) return null;
  const mime = firstString(
    record?.media_type, record?.mime_type, record?.mime,
    nestedField(record, ['media_type', 'mime_type', 'mime']),
    dataUrlMime(url),
  );
  const declaredType = firstString(record?.type, record?.kind, record?.media_kind);
  const kind = mediaKind(mime, declaredType, url);
  if (!kind) return null;
  const name = basename(
    firstString(
      record?.name, record?.filename, record?.file_name,
      nestedField(record, ['name', 'filename', 'file_name']),
    ),
  );
  const size = nestedNumber(record, ['size', 'bytes']);
  return {
    kind, url,
    ...(name ? { name } : {}),
    ...(mime ? { mime } : {}),
    ...(size !== undefined ? { size } : {}),
  };
}

function mediaItemId(kind: SentMediaKind, url: string, index: number): string {
  let hash = 0;
  for (let position = 0; position < url.length; position += 1) {
    hash = (hash * 31 + url.charCodeAt(position)) | 0;
  }
  return `media-${kind}-${index}-${(hash >>> 0).toString(36)}`;
}

/**
 * Text a user message actually shows. Multimodal messages keep their prompt in
 * `text`/`input_text` blocks; attachments themselves never become bubble text.
 */
export function messageText(content: unknown): string {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content.flatMap((block) => {
    if (typeof block === 'string') return [block];
    const record = asRecord(block);
    if (!record) return [];
    const type = typeof record.type === 'string' ? record.type : '';
    if ((type === 'text' || type === 'input_text') && typeof record.text === 'string') return [record.text];
    return [];
  }).join('\n\n').trim();
}

/**
 * Ordered, de-duplicated media references a stored user message carries.
 * Content blocks are authoritative; metadata-provided attachment arrays are a
 * defensive secondary source. Only image/video/PDF identities become cards;
 * remote, local-path and unknown payloads stay safe placeholders.
 */
export function extractSentMedia(content: unknown, metadata?: Record<string, unknown> | null): SentMediaItem[] {
  const found: Array<{ kind: SentMediaKind; url: string; name?: string; mime?: string; size?: number }> = [];
  if (Array.isArray(content)) {
    for (const block of content) {
      const record = asRecord(block);
      if (!record) continue;
      const type = typeof record.type === 'string' ? record.type.trim().toLowerCase() : '';
      if (type === 'text' || type === 'input_text') continue;
      const entry = mediaEntry(record);
      if (entry) found.push(entry);
    }
  }
  if (metadata && typeof metadata === 'object') {
    for (const key of ['attachments', 'images', 'media', 'videos', 'sent_media', 'user_attachments']) {
      const list = metadata[key];
      if (!Array.isArray(list)) continue;
      for (const item of list) {
        const entry = mediaEntry(item);
        if (entry) found.push(entry);
      }
    }
  }
  const seen = new Set<string>();
  const items: SentMediaItem[] = [];
  for (const entry of found) {
    const key = `${entry.kind}\0${entry.url}`;
    if (seen.has(key)) continue;
    seen.add(key);
    items.push({ id: mediaItemId(entry.kind, entry.url, items.length), ...entry });
  }
  return items;
}

/** Durable image refs are content addressed by the same SHA-256 the local staging store uses. */
function attachmentDigest(url: string): string | null {
  const match = /^atlas-attachment:\/\/([0-9a-f]{64})$/i.exec(url);
  return match ? match[1].toLowerCase() : null;
}

function immediateAsset(item: SentMediaItem): MediaAsset {
  const url = item.url;
  if (/^data:/i.test(url)) {
    const mime = dataUrlMime(url);
    const expected = item.kind === 'pdf' ? PDF_MIME : item.kind === 'video' ? 'video/' : 'image/';
    const matches = item.kind === 'pdf' ? mime === expected : mime.startsWith(expected);
    return matches
      ? { state: 'ready', url, source: 'inline' }
      : { state: 'unavailable', reason: '媒体类型不受支持' };
  }
  if (/^blob:/i.test(url)) return { state: 'ready', url, source: 'inline' };
  if (attachmentDigest(url)) return { state: 'pending' };
  // Remote and unknown locations are never fetched or embedded from a stored transcript.
  if (/^https?:/i.test(url)) return { state: 'unavailable', reason: '远程媒体' };
  if (/^file:/i.test(url) || /^[a-z]:[\\/]/i.test(url) || url.startsWith('/') || url.startsWith('\\\\')) {
    return { state: 'unavailable', reason: '本地附件不可用' };
  }
  return { state: 'unavailable', reason: '无法识别的媒体地址' };
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function mediaLabel(item: SentMediaItem, index: number): string {
  if (item.name) return item.name;
  if (item.kind === 'video') return t(`视频 ${index + 1}`);
  if (item.kind === 'pdf') return `PDF ${index + 1}`;
  return t(`图片 ${index + 1}`);
}

/** Host API base: explicit prop, then the desktop bridge, then the local default. */
function resolveApiBaseUrl(configured?: string): string {
  const desktop = typeof window === 'undefined' ? undefined : window.atlasDesktop?.apiBaseUrl;
  return (configured?.trim() || desktop?.trim() || DEFAULT_API_BASE_URL).replace(/\/+$/, '');
}

function attachmentApiUrl(apiBaseUrl: string, digest: string): string {
  return `${apiBaseUrl}/api/attachments/${digest}`;
}

/**
 * Check that the Host can serve this durable attachment before the gallery
 * commits to its URL. A single-byte range keeps the probe from downloading the
 * whole payload; the body is cancelled immediately. A mismatched media type is
 * treated as unavailable so the caller can fall back to local staging instead
 * of rendering a broken image.
 */
async function apiAttachmentAvailable(url: string, kind: SentMediaKind): Promise<boolean> {
  if (typeof fetch !== 'function') return false;
  try {
    const response = await fetch(url, { headers: { Range: 'bytes=0-0' } });
    const contentType = response.headers?.get?.('content-type')?.trim().toLowerCase() ?? '';
    const expected = kind === 'pdf' ? PDF_MIME : kind === 'video' ? 'video/' : 'image/';
    const usable = response.ok
      && (!contentType || (kind === 'pdf' ? contentType === expected : contentType.startsWith(expected)));
    const body = response.body as { cancel?: () => Promise<unknown> } | null;
    if (body && typeof body.cancel === 'function') {
      try { void Promise.resolve(body.cancel()).catch(() => undefined); } catch { /* already consumed */ }
    }
    return usable;
  } catch {
    return false;
  }
}

export interface SentMediaGalleryProps {
  items: SentMediaItem[];
  className?: string;
  /** Backend base URL; defaults to the desktop bridge or `http://127.0.0.1:8765`. */
  apiBaseUrl?: string;
}

/**
 * Sent media echo for a user message: an ordered thumbnail grid above the bubble
 * and an in-session viewer. Images and closed videos share one navigation set.
 */
export function SentMediaGallery({ items, className, apiBaseUrl }: SentMediaGalleryProps) {
  const [resolved, setResolved] = useState<Record<string, MediaAsset>>({});
  const [previewId, setPreviewId] = useState<string | null>(null);
  const objectUrls = useRef(new Map<string, string>());
  const closeButton = useRef<HTMLButtonElement>(null);
  const resolvedRef = useRef(resolved);
  resolvedRef.current = resolved;
  const inFlight = useRef(new Set<string>());
  const fallbackTried = useRef(new Set<string>());
  const mounted = useRef(true);
  const apiBase = resolveApiBaseUrl(apiBaseUrl);

  const assetFor = useCallback((item: SentMediaItem): MediaAsset =>
    resolved[item.id] ?? immediateAsset(item), [resolved]);

  /** Last-resort local copy: the staged blob survives only in this renderer profile. */
  const restoreStaged = useCallback(async (itemId: string, digest: string): Promise<MediaAsset> => {
    const existing = objectUrls.current.get(itemId);
    if (existing) return { state: 'ready', url: existing, source: 'staged' };
    try {
      const blob = await loadStagedAttachment(`sha256:${digest}`);
      if (!blob || typeof URL.createObjectURL !== 'function') {
        return { state: 'unavailable', reason: '本地附件不可用' };
      }
      const url = URL.createObjectURL(blob);
      objectUrls.current.set(itemId, url);
      return { state: 'ready', url, source: 'staged' };
    } catch {
      return { state: 'unavailable', reason: '本地附件不可用' };
    }
  }, []);

  useEffect(() => {
    for (const item of items) {
      const digest = attachmentDigest(item.url);
      if (!digest || resolvedRef.current[item.id] || inFlight.current.has(item.id)) continue;
      inFlight.current.add(item.id);
      void (async () => {
        const apiUrl = attachmentApiUrl(apiBase, digest);
        const asset: MediaAsset = await apiAttachmentAvailable(apiUrl, item.kind)
          ? { state: 'ready', url: apiUrl, source: 'api' }
          : await restoreStaged(item.id, digest);
        if (!mounted.current) {
          if (asset.state === 'ready' && asset.source === 'staged') {
            try { URL.revokeObjectURL(asset.url); } catch { /* renderer already gone */ }
            objectUrls.current.delete(item.id);
          }
          return;
        }
        setResolved((current) => current[item.id] ? current : { ...current, [item.id]: asset });
      })().finally(() => { inFlight.current.delete(item.id); });
    }
  }, [items, apiBase, restoreStaged]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const url of objectUrls.current.values()) {
        try { URL.revokeObjectURL(url); } catch { /* the renderer is already gone */ }
      }
      objectUrls.current.clear();
    };
  }, []);

  const fail = useCallback((item: SentMediaItem, reason: string) => {
    setResolved((current) => current[item.id]?.state === 'ready' ? current : { ...current, [item.id]: { state: 'unavailable', reason } });
  }, []);

  /**
   * A Host-rendered URL failing in the media element is not proof the bytes are
   * gone: the same digest may still be staged locally. Fall back once, then
   * report the original failure if staging cannot help.
   */
  const recover = useCallback((item: SentMediaItem, reason: string) => {
    const digest = attachmentDigest(item.url);
    const asset = resolvedRef.current[item.id];
    if (digest && asset?.state === 'ready' && asset.source === 'api' && !fallbackTried.current.has(item.id)) {
      fallbackTried.current.add(item.id);
      void restoreStaged(item.id, digest).then((next) => {
        if (!mounted.current) return;
        setResolved((current) => ({
          ...current,
          [item.id]: next.state === 'ready' ? next : { state: 'unavailable', reason: '本地附件不可用' },
        }));
      });
      return;
    }
    fail(item, reason);
  }, [fail, restoreStaged]);

  const previewable = items
    .filter((item) => item.kind !== 'pdf')
    .map((item) => ({ item, asset: assetFor(item) }))
    .filter((entry): entry is { item: SentMediaItem; asset: Extract<MediaAsset, { state: 'ready' }> } => entry.asset.state === 'ready');
  const previewIndex = previewId ? previewable.findIndex((entry) => entry.item.id === previewId) : -1;
  const preview = previewIndex >= 0 ? previewable[previewIndex] : null;

  useEffect(() => {
    if (!preview) return;
    closeButton.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        setPreviewId(null);
        return;
      }
      if (previewable.length < 2) return;
      const delta = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : 0;
      if (!delta) return;
      event.preventDefault();
      const next = (previewIndex + delta + previewable.length) % previewable.length;
      setPreviewId(previewable[next].item.id);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [preview, previewIndex, previewable]);

  if (!items.length) return null;

  const move = (delta: number) => {
    if (!previewable.length) return;
    const next = (previewIndex + delta + previewable.length) % previewable.length;
    setPreviewId(previewable[next].item.id);
  };

  return <div data-sent-media-gallery className={cn('flex max-w-full flex-wrap justify-end gap-2', className)}
    aria-label={t(`已发送媒体（${items.length}）`)}>
    {items.map((item, index) => {
      const asset = assetFor(item);
      const label = mediaLabel(item, index);
      if (asset.state === 'ready') {
        if (item.kind === 'pdf') {
          const title = [label, item.size ? formatBytes(item.size) : ''].filter(Boolean).join(' · ');
          return <a key={item.id} data-media-kind="pdf" href={asset.url} target="_blank" rel="noreferrer noopener"
            aria-label={t(`打开 PDF ${label}`)} title={t(`${title}（在新窗口打开）`)}
            className="pressable flex size-20 shrink-0 flex-col items-center justify-center gap-1 rounded-xl bg-sunken px-1 text-center no-underline ring-1 ring-line hover:bg-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand">
            <FileText size={18} className="text-fg-2" aria-hidden="true" />
            <span className="line-clamp-2 text-[10px] leading-tight text-fg-3">{t(`打开 PDF`)}</span>
          </a>;
        }
        return <button key={item.id} type="button" data-media-kind={item.kind}
          aria-label={item.kind === 'video' ? `播放${label}` : `放大${label}`}
          title={item.kind === 'video' ? `${label}（点击播放）` : label}
          onClick={() => setPreviewId(item.id)}
          className="pressable relative size-20 shrink-0 overflow-hidden rounded-xl bg-sunken ring-1 ring-line focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand">
          {item.kind === 'video'
            ? <>
              <video src={asset.url} muted playsInline preload="metadata" aria-hidden="true"
                className="size-full object-cover" onError={() => recover(item, '视频无法预览')} />
              <span className="pointer-events-none absolute inset-0 grid place-items-center" aria-hidden="true">
                <span className="grid size-7 place-items-center rounded-full bg-black/55 text-white backdrop-blur-sm"><Play size={13} fill="currentColor" /></span>
              </span>
            </>
            : <img src={asset.url} alt={label} loading="lazy" decoding="async"
              className="size-full object-cover" onError={() => recover(item, '图片无法预览')} />}
        </button>;
      }
      return <div key={item.id} data-media-kind={item.kind} data-media-placeholder={asset.state}
        role="img" aria-label={`${label}：${asset.state === 'pending' ? '加载中' : asset.reason}`}
        title={asset.state === 'pending' ? '正在读取已发送附件' : asset.reason}
        className="flex size-20 shrink-0 flex-col items-center justify-center gap-1 rounded-xl bg-sunken px-1 text-center ring-1 ring-line">
        {asset.state === 'pending'
          ? <Loader2 size={16} className="animate-spin text-fg-3" aria-hidden="true" />
          : item.kind === 'video'
            ? <Video size={16} className="text-fg-3" aria-hidden="true" />
            : item.kind === 'pdf'
              ? <FileText size={16} className="text-fg-3" aria-hidden="true" />
              : <ImageOff size={16} className="text-fg-3" aria-hidden="true" />}
        {asset.state === 'unavailable' && /^https?:/i.test(item.url) && <Globe2 size={12} className="text-fg-3" aria-hidden="true" />}
        <span className="line-clamp-2 text-[10px] leading-tight text-fg-3">
          {asset.state === 'pending' ? t("加载中") : asset.reason}
        </span>
      </div>;
    })}
    {preview && createPortal(<div className="fixed inset-0 z-[130] flex flex-col bg-black/75 p-3 @min-[520px]:p-5"
      role="dialog" aria-modal="true" aria-label={t("已发送媒体预览")}
      onClick={(event) => { if (event.target === event.currentTarget) setPreviewId(null); }}>
      <div className="flex justify-end">
        <button ref={closeButton} type="button" aria-label={t("关闭预览")} onClick={() => setPreviewId(null)}
          className="grid size-9 place-items-center rounded-full bg-white/10 text-white hover:bg-white/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white">
          <X size={18} />
        </button>
      </div>
      <div className="flex min-h-0 flex-1 items-center justify-center gap-2">
        {previewable.length > 1 && <button type="button" aria-label={t("上一个媒体")} onClick={() => move(-1)}
          className="grid size-10 shrink-0 place-items-center rounded-full bg-white/10 text-white hover:bg-white/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white">
          <ChevronLeft size={20} />
        </button>}
        {preview.item.kind === 'video'
          ? <video src={preview.asset.url} controls playsInline
            className="max-h-[82vh] max-w-[88vw] rounded-xl bg-black" aria-label={mediaLabel(preview.item, previewIndex)} />
          : <img src={preview.asset.url} alt={mediaLabel(preview.item, previewIndex)}
            className="max-h-[82vh] max-w-[88vw] rounded-xl object-contain shadow-2xl" />}
        {previewable.length > 1 && <button type="button" aria-label={t("下一个媒体")} onClick={() => move(1)}
          className="grid size-10 shrink-0 place-items-center rounded-full bg-white/10 text-white hover:bg-white/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white">
          <ChevronRight size={20} />
        </button>}
      </div>
      <p className="mt-2 text-center text-[12px] tabular-nums text-white/80">
        {previewIndex + 1} / {previewable.length} · {preview.item.kind === 'video' ? t("视频") : t("图片")}
      </p>
    </div>, document.body)}
  </div>;
}

export default SentMediaGallery;