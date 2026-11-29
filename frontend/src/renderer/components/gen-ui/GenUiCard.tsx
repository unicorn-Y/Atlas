import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, Copy, Download, LoaderCircle, Maximize2, Minimize2, RotateCcw, SlidersHorizontal } from 'lucide-react';
import { useAtlasStore } from '../../store/useAtlasStore';
import GenUiFrame, { type GenUiFrameHandle, type GenUiTweakGroup } from './GenUiFrame';
import TweakPanel, { type GenUiTweakValues } from './TweakPanel';
import {
  exportGenUiDocument,
  putGenUiState,
  resolveGenUiDocument,
  type GenUiResolveResponse,
  type GenUiWidgetState,
} from './genUiClient';
import type { GenUiReference } from './references';

export const GEN_UI_INLINE_DEFAULT_HEIGHT = 240;
export const GEN_UI_INLINE_MAX_HEIGHT = 10_000;

/** Inline height bounds: 240px initial, 10 000px hard ceiling. */
export function clampGenUiHeight(value: number): number {
  if (!Number.isFinite(value)) return GEN_UI_INLINE_DEFAULT_HEIGHT;
  return Math.min(GEN_UI_INLINE_MAX_HEIGHT, Math.max(GEN_UI_INLINE_DEFAULT_HEIGHT, Math.round(value)));
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char] ?? char));
}

export function genUiTitle(reference: GenUiReference): string {
  if (reference.title) return reference.title;
  const stem = reference.path.split(/[\\/]/).pop()?.replace(/\.html$/i, '') ?? '';
  return stem ? stem.split('-').filter(Boolean).map((part) => part[0]?.toUpperCase() + part.slice(1)).join(' ') : '可视化';
}

export function exportFilename(reference: GenUiReference): string {
  const raw = reference.title?.trim() || reference.path.split(/[\\/]/).pop()?.replace(/\.html$/i, '') || 'visualization';
  const slug = raw.replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^[-._]+|[-._]+$/g, '');
  return `${slug || 'visualization'}.html`;
}

/** Standalone export: the fragment remains editable source, the wrapper is disposable. */
export function buildGenUiExportHtml(fragment: string, title: string): string {
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">`
    + `<title>${escapeHtml(title)}</title>`
    + `<style>:root{color-scheme:light dark;--background:#fff;--foreground:#1f2430;--card:#fff;--card-foreground:#1f2430;--muted:#f3f4f6;--muted-foreground:#6b7280;--border:#e5e7eb;--primary:#111827;--primary-foreground:#fff;--viz-series-1:#2563eb;--viz-series-2:#16a34a;--viz-series-3:#ea580c;--viz-series-4:#7c3aed;--viz-series-5:#0891b2;--viz-series-6:#ca8a04}@media (prefers-color-scheme:dark){:root{--background:#0f1117;--foreground:#e7e9ee;--card:#161922;--card-foreground:#e7e9ee;--muted:#232735;--muted-foreground:#9aa1ad;--border:#2a2f3d;--primary:#e7e9ee;--primary-foreground:#111827}}html,body{margin:0;padding:0;background:var(--background);color:var(--foreground);font:400 14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}*,*::before,*::after{box-sizing:border-box}</style>`
    + `</head><body>${fragment}`
    + `<script>window.zcode=window.zcode||{widgetState:null,setWidgetState:function(){return Promise.resolve()},sendFollowUpMessage:function(){return Promise.resolve()},openExternal:function(input){if(input&&input.href)window.open(input.href,'_blank','noopener');return Promise.resolve()}};</script>`
    + `</body></html>`;
}

function dataUrlToBlob(dataUrl: string): Blob {
  const comma = dataUrl.indexOf(',');
  if (comma < 0) throw new Error('图片数据无效');
  const header = dataUrl.slice(0, comma);
  const body = dataUrl.slice(comma + 1);
  const binary = atob(body);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  const type = /data:([^;]+)/.exec(header)?.[1] ?? 'image/png';
  return new Blob([bytes], { type });
}

export async function copyImageDataUrl(dataUrl: string): Promise<void> {
  const blob = dataUrlToBlob(dataUrl);
  if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') {
    throw new Error('当前环境不支持复制图片');
  }
  await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
}

export function downloadTextFile(filename: string, content: string, type = 'text/html'): void {
  const blob = new Blob([content], { type });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function originalTweakValues(groups: GenUiTweakGroup[]): GenUiTweakValues {
  return Object.fromEntries(groups.flatMap((group) => group.controls.map((control) => [control.id, control.value])));
}

export interface GenUiCardProps {
  reference: GenUiReference;
  workspacePath?: string;
  sessionId?: string;
  apiBaseUrl?: string;
  store?: { sendMessage: (content: string) => Promise<unknown> };
  loadDocument?: (reference: GenUiReference, signal?: AbortSignal) => Promise<GenUiResolveResponse>;
  onSendFollowUpMessage?: (message: string, title?: string) => void;
  className?: string;
}

/**
 * One inline Gen UI card in the conversation: a sandboxed preview, bounded
 * height, inline/expanded modes, copy-image and standalone export.
 */
export default function GenUiCard({
  reference,
  workspacePath: workspaceProp,
  sessionId: sessionProp,
  apiBaseUrl: apiProp,
  store,
  loadDocument,
  onSendFollowUpMessage,
  className = '',
}: GenUiCardProps) {
  const storeApiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const storeSessionId = useAtlasStore((state) => state.activeConversationId ?? '');
  const storeWorkspace = useAtlasStore((state) => {
    const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
    return conversation?.worktree_path || conversation?.workspace || '';
  });
  const apiBaseUrl = apiProp ?? storeApiBaseUrl;
  const sessionId = sessionProp ?? storeSessionId;
  const workspacePath = workspaceProp ?? storeWorkspace;

  const [document, setDocument] = useState<GenUiResolveResponse | null>(null);
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [height, setHeight] = useState(GEN_UI_INLINE_DEFAULT_HEIGHT);
  const [expanded, setExpanded] = useState(false);
  const [copying, setCopying] = useState(false);
  const [tweakGroups, setTweakGroups] = useState<GenUiTweakGroup[]>([]);
  const [tweakValues, setTweakValues] = useState<GenUiTweakValues>({});
  const [previewOriginal, setPreviewOriginal] = useState(false);
  const [tweaksOpen, setTweaksOpen] = useState(false);
  const [tweaksBusy, setTweaksBusy] = useState(false);
  const [tweaksError, setTweaksError] = useState('');
  const [confirmDraft, setConfirmDraft] = useState<{ prompt: string; title?: string } | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  const [announcement, setAnnouncement] = useState('');
  const frameRef = useRef<GenUiFrameHandle>(null);
  const loadDocumentRef = useRef(loadDocument);
  loadDocumentRef.current = loadDocument;
  const title = document?.title || genUiTitle(reference);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setPhase('loading');
    setError('');
    setDocument(null);
    const load = loadDocumentRef.current ?? (apiBaseUrl && workspacePath && sessionId
      ? (ref: GenUiReference, signal?: AbortSignal) => resolveGenUiDocument(apiBaseUrl, { workspacePath, sessionId }, ref, signal)
      : null);
    if (!load) {
      setPhase('error');
      setError('缺少工作区或会话上下文，无法加载可视化。');
      return () => { cancelled = true; controller.abort(); };
    }
    void load(reference, controller.signal).then((resolved) => {
      if (cancelled) return;
      setDocument(resolved);
      setHeight(clampGenUiHeight(resolved.height?.default ?? GEN_UI_INLINE_DEFAULT_HEIGHT));
      setPhase('ready');
    }).catch((reason: unknown) => {
      if (cancelled) return;
      setPhase('error');
      setError(reason instanceof Error ? reason.message : String(reason));
    });
    return () => { cancelled = true; controller.abort(); };
  }, [reference.path, reference.title, reference.mode, workspacePath, sessionId, apiBaseUrl, retryKey]);

  useEffect(() => {
    if (!expanded) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setExpanded(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [expanded]);

  const send = useCallback((message: string, followUpTitle?: string) => {
    if (onSendFollowUpMessage) {
      onSendFollowUpMessage(message, followUpTitle);
      return;
    }
    if (store) {
      void store.sendMessage(message);
      return;
    }
    void useAtlasStore.getState().sendMessage(message);
  }, [onSendFollowUpMessage, store]);

  const persistState = useCallback((state: GenUiWidgetState) => {
    if (!apiBaseUrl || !workspacePath || !sessionId) return;
    const statePath = document?.path ?? reference.path;
    void putGenUiState(apiBaseUrl, { workspacePath, sessionId }, statePath, state).catch(() => undefined);
  }, [apiBaseUrl, document?.path, reference.path, sessionId, workspacePath]);

  const applyTweaks = useCallback((values: GenUiTweakValues) => {
    frameRef.current?.applyTweaks(values);
  }, []);

  const handleTweakChange = (values: GenUiTweakValues) => {
    setTweakValues(values);
    setPreviewOriginal(false);
    applyTweaks(values);
  };

  const handlePreviewOriginal = (original: boolean) => {
    setPreviewOriginal(original);
    applyTweaks(original ? originalTweakValues(tweakGroups) : tweakValues);
  };

  const handleSubmitTweaks = async (values: GenUiTweakValues) => {
    setTweaksBusy(true);
    setTweaksError('');
    try {
      send(`GenUI 设计调整「${title}」：${JSON.stringify(values)}`);
      setAnnouncement('设计变更已提交');
    } catch (reason) {
      setTweaksError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setTweaksBusy(false);
    }
  };

  const copyImage = async () => {
    setCopying(true);
    setError('');
    try {
      const dataUrl = await frameRef.current?.requestImage();
      if (!dataUrl) throw new Error('可视化尚未就绪');
      await copyImageDataUrl(dataUrl);
      setAnnouncement('已复制可视化图片');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setCopying(false);
    }
  };

  const exportDocument = async () => {
    setError('');
    try {
      // The server builds the full offline standalone shell (bundled D3 /
      // Lucide / Floating UI + sandboxed inner kit). The local wrapper stays
      // as the fallback for injected loaders and disconnected workspaces.
      const serverAvailable = !loadDocument && apiBaseUrl && workspacePath;
      if (serverAvailable) {
        try {
          const exported = await exportGenUiDocument(apiBaseUrl, workspacePath, reference);
          downloadTextFile(exported.filename, exported.html);
          setAnnouncement('已导出可视化 HTML');
          return;
        } catch {
          // Fall through to the local wrapper when the backend is unreachable.
        }
      }
      if (document?.html) {
        downloadTextFile(exportFilename(reference), buildGenUiExportHtml(document.html, title));
      } else if (apiBaseUrl && workspacePath) {
        const exported = await exportGenUiDocument(apiBaseUrl, workspacePath, reference);
        downloadTextFile(exported.filename, exported.html);
      } else {
        throw new Error('缺少导出所需的工作区上下文');
      }
      setAnnouncement('已导出可视化 HTML');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };

  const controls = useMemo(() => <div role="toolbar" aria-label={title} className="flex shrink-0 items-center gap-0.5">
    <button type="button" title="复制图片" aria-label="复制图片" disabled={phase !== 'ready' || copying}
      onClick={() => void copyImage()}
      className="grid size-7 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40">
      {copying ? <LoaderCircle size={13} className="animate-spin" /> : <Copy size={13} />}
    </button>
    <button type="button" title="导出 HTML" aria-label="导出 HTML" disabled={phase !== 'ready'}
      onClick={() => void exportDocument()}
      className="grid size-7 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40">
      <Download size={13} />
    </button>
    {tweakGroups.length > 0 && <button type="button" title="调整设计" aria-label="调整设计" aria-pressed={tweaksOpen}
      onClick={() => setTweaksOpen((value) => !value)}
      className={`grid size-7 place-items-center rounded-md hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand ${tweaksOpen ? 'bg-brand-soft text-brand' : 'text-fg-2 hover:text-fg'}`}>
      <SlidersHorizontal size={13} />
    </button>}
    <button type="button" title={expanded ? '收起' : '展开'} aria-label={expanded ? '收起可视化' : '展开可视化'}
      onClick={() => setExpanded((value) => !value)}
      className="grid size-7 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
      {expanded ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
    </button>
  </div>, [announcement, copying, expanded, phase, tweakGroups.length, tweaksOpen, title]);

  const tweakPanel = tweaksOpen && tweakGroups.length > 0
    ? <TweakPanel groups={tweakGroups} values={tweakValues} previewOriginal={previewOriginal} busy={tweaksBusy} error={tweaksError}
      onChange={handleTweakChange} onPreviewOriginal={handlePreviewOriginal} onSubmit={(values) => void handleSubmitTweaks(values)} />
    : null;

  const frameHeight = expanded ? '100%' : height;
  const card = <section
    role={expanded ? 'dialog' : undefined}
    aria-modal={expanded ? true : undefined}
    aria-label={expanded ? `可视化：${title}` : undefined}
    className={expanded
      ? 'flex h-[85vh] w-[min(1100px,94vw)] max-w-none flex-col overflow-hidden rounded-2xl border border-line bg-panel shadow-2xl'
      : 'group overflow-hidden rounded-xl border border-line bg-panel'}
    onClick={expanded ? (event) => event.stopPropagation() : undefined}
  >
    <header className="flex min-h-9 shrink-0 items-center gap-2 border-b border-line px-3 py-1.5">
      <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg" title={title}>{title}</span>
      {document && <span className="shrink-0 text-[10px] text-fg-3">{reference.mode === 'wide' ? '宽视图' : document.size > 1024 ? `${Math.round(document.size / 1024)} KB` : 'HTML'}</span>}
      {controls}
    </header>
    {phase === 'loading' && <div role="status" className="flex items-center gap-2 px-3.5 py-6 text-[12px] text-fg-3"><LoaderCircle size={14} className="animate-spin text-brand" />正在加载可视化…</div>}
    {phase === 'error' && <div role="alert" className="flex flex-wrap items-center gap-2 px-3.5 py-4 text-[12px] text-fg-2">
      <AlertCircle size={14} className="text-danger" />
      <span className="min-w-0 flex-1 break-words">{error || '可视化加载失败'}</span>
      <button type="button" onClick={() => setRetryKey((value) => value + 1)} className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[11.5px] hover:bg-hover"><RotateCcw size={12} />重试</button>
    </div>}
    {phase === 'ready' && document && <div className={expanded ? 'min-h-0 flex-1' : ''} style={expanded ? undefined : { height }}>
      <GenUiFrame
        ref={frameRef}
        title={`Gen UI：${title}`}
        sandboxHtml={document.sandboxHtml}
        height={frameHeight}
        onHeight={(next) => { if (!expanded) setHeight(clampGenUiHeight(next)); }}
        onState={persistState}
        onFollowUp={(prompt, followUpTitle) => setConfirmDraft({ prompt, title: followUpTitle })}
        onTweaks={(groups) => {
          setTweakGroups(groups);
          setTweakValues(originalTweakValues(groups));
        }}
        onOpenExternal={(href) => {
          try {
            const url = new URL(href);
            if (url.protocol === 'https:' || url.protocol === 'http:') window.open(url.href, '_blank', 'noopener,noreferrer');
          } catch { /* invalid links are ignored */ }
        }}
        onError={(message) => setError(message)}
      />
    </div>}
    {phase === 'ready' && !expanded && tweakPanel}
    {(error || announcement) && phase === 'ready' && <div aria-live="polite" className="border-t border-line px-3 py-1.5 text-[11px]">
      {error ? <span role="alert" className="text-danger">{error}</span> : <span className="sr-only">{announcement}</span>}
    </div>}
  </section>;

  return <div
    data-testid="gen-ui-card"
    data-gen-ui-phase={phase}
    data-gen-ui-mode={reference.mode ?? 'inline'}
    data-gen-ui-expanded={expanded ? 'true' : undefined}
    className={expanded ? 'fixed inset-0 z-[140] flex items-center justify-center bg-black/60 p-4' : `my-3 w-full ${className}`}
    onClick={expanded ? () => setExpanded(false) : undefined}
  >
    {card}
    {expanded && <div data-testid="gen-ui-backdrop" aria-hidden="true" className="absolute inset-0 -z-10" />}
    {confirmDraft && <div role="dialog" aria-modal="true" aria-label="确认页面请求" className="fixed inset-0 z-[160] flex items-center justify-center bg-black/50 p-4"
      onClick={(event) => { event.stopPropagation(); setConfirmDraft(null); }}>
      <div className="w-[min(560px,94vw)] rounded-xl border border-line bg-panel p-4 shadow-xl" onClick={(event) => event.stopPropagation()}>
        <h3 className="m-0 text-[14px] font-semibold text-fg">页面请求</h3>
        <p className="mb-2 mt-1 text-[12px] text-fg-2">{title}</p>
        <textarea aria-label="页面请求内容" rows={6} value={confirmDraft.prompt}
          onChange={(event) => setConfirmDraft((draft) => draft ? { ...draft, prompt: event.target.value } : draft)}
          className="w-full resize-y rounded-lg border border-line bg-surface p-2 text-[12.5px] text-fg outline-none focus-visible:ring-1 focus-visible:ring-brand" />
        <div className="mt-2 flex justify-end gap-2">
          <button type="button" onClick={() => setConfirmDraft(null)} className="rounded-md px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">取消</button>
          <button type="button" disabled={!confirmDraft.prompt.trim()} onClick={() => {
            send(confirmDraft.prompt.trim(), confirmDraft.title);
            setConfirmDraft(null);
            setAnnouncement('已发送页面请求');
          }} className="rounded-md bg-brand px-3 py-1.5 text-[12px] font-medium text-on-primary hover:brightness-110 disabled:opacity-45">发送</button>
        </div>
      </div>
    </div>}
  </div>;
}
