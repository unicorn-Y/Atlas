/**
 * FilesPanel 的 Phase 2 文档预览接入：PDF / 表格 / Office 统一走前端原生 Body。
 *
 * 内容通过后端 `rawFileUrl` 流式读取（Electron 渲染进程没有文件系统权限），
 * 读取时显示字节进度并在超过上限时降级；旧二进制 Office 格式直接使用面板
 * 已有的隔离 iframe 作为 `fallback`，不白屏、不伪造内容。
 */
import { t } from '../../../services/i18n';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { AlertTriangle, RotateCcw } from 'lucide-react';
import { backend } from '../../../store/useAtlasStore';
import { DocumentPreview } from './DocumentPreview';
import { LoadingIndicator } from './components/LoadingIndicator';
import { ProgressBar } from './components/ProgressBar';
import type { DocumentCitation } from './document/contract';
import { EXCEL_EXTENSIONS } from './excel/index';
import { OFFICE_EXTENSIONS } from './office/index';
import { isLegacyOffice, officeFormat } from './office/format';
import { PDF_EXTENSIONS } from './pdf/index';
import {
  registerDocumentPreview as registerHostDocumentPreview,
  type DocumentPreviewProps as HostDocumentPreviewProps,
} from '../documentPreviewRegistry';

/** 前端原生预览一次最多读取的字节数（后端 raw 接口自身上限 50 MB）。 */
export const MAX_NATIVE_PREVIEW_BYTES = 64 * 1024 * 1024;

/** PDF 接入的稳定渲染器 id。 */
export const FILES_PANEL_PDF_PREVIEW_ID = 'atlas/document-preview-pdf';
/** 表格接入的稳定渲染器 id。 */
export const FILES_PANEL_EXCEL_PREVIEW_ID = 'atlas/document-preview-excel';
/** Office 接入的稳定渲染器 id。 */
export const FILES_PANEL_OFFICE_PREVIEW_ID = 'atlas/document-preview-office';

type LoadState =
  | { readonly kind: 'loading'; readonly loaded: number; readonly total: number }
  | { readonly kind: 'failed'; readonly message: string }
  | { readonly kind: 'ready'; readonly data: Uint8Array };

/** 流式读取并显示进度；超过上限提前失败。 */
async function fetchPreviewBytes(
  url: string,
  signal: AbortSignal,
  onProgress: (loaded: number, total: number) => void,
): Promise<Uint8Array> {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const declared = Number(response.headers.get('Content-Length') ?? 0);
  if (declared > MAX_NATIVE_PREVIEW_BYTES) throw new Error(t(`文件 ${(declared / 1_048_576).toFixed(1)} MB，超过原生预览上限`));
  const reader = response.body?.getReader();
  if (reader === undefined) {
    const buffer = await response.arrayBuffer();
    if (buffer.byteLength > MAX_NATIVE_PREVIEW_BYTES) throw new Error(t("文件超过原生预览上限"));
    onProgress(buffer.byteLength, buffer.byteLength);
    return new Uint8Array(buffer);
  }
  const chunks: Uint8Array[] = [];
  let loaded = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    loaded += value.byteLength;
    if (loaded > MAX_NATIVE_PREVIEW_BYTES) { await reader.cancel(); throw new Error(t("文件超过原生预览上限")); }
    chunks.push(value);
    onProgress(loaded, declared);
  }
  const merged = new Uint8Array(loaded);
  let offset = 0;
  for (const chunk of chunks) { merged.set(chunk, offset); offset += chunk.byteLength; }
  return merged;
}

interface NativeHostProps extends HostDocumentPreviewProps {
  readonly kind: 'pdf' | 'excel' | 'office';
}

/**
 * 旧注册表 → 新 DocumentPreview 的桥。
 * @param props - 面板的 file/workspace/fallback 与引用回调。
 * @returns 原生预览、加载进度，或明确的降级。
 */
function NativeDocumentPreview({ file, workspace, fallback, kind, onCiteToChat, onOpenExternal }: NativeHostProps): ReactNode {
  const [state, setState] = useState<LoadState>({ kind: 'loading', loaded: 0, total: 0 });
  const [attempt, setAttempt] = useState(0);
  const generation = useRef(0);

  // 旧二进制 Office 格式不做前端解析，直接保留面板既有的隔离渲染。
  const legacy = kind === 'office' && isLegacyOffice(officeFormat(file.path));

  useEffect(() => {
    if (legacy || !workspace || workspace.startsWith('ssh://')) return;
    const current = ++generation.current;
    const controller = new AbortController();
    setState({ kind: 'loading', loaded: 0, total: 0 });
    void fetchPreviewBytes(backend.rawFileUrl(workspace, file.path), controller.signal, (loaded, total) => {
      if (generation.current === current) setState({ kind: 'loading', loaded, total });
    }).then(
      (data) => { if (generation.current === current) setState({ kind: 'ready', data }); },
      (error: unknown) => {
        if (generation.current !== current || controller.signal.aborted) return;
        setState({ kind: 'failed', message: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => { controller.abort(); };
  }, [attempt, file.path, legacy, workspace]);

  if (legacy) {
    // 旧二进制格式：保留后端的隔离预览 iframe，并始终给出“外部程序打开”出口。
    return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-office-legacy-fallback>
      <div role="note" className="flex shrink-0 items-center gap-2 border-b border-line bg-warn-soft px-2.5 py-1.5 text-[11px] text-fg-2">
        <AlertTriangle size={12} className="shrink-0 text-warn" />
        <span className="min-w-0 flex-1 truncate">{t(`旧二进制 Office 格式不做前端解析；下面是隔离预览，失败时可用外部程序打开。`)}</span>
        {onOpenExternal !== undefined && <button type="button" onClick={() => { onOpenExternal(file.path); }}
          className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-brand hover:bg-hover">{t("用外部程序打开")}</button>}
      </div>
      {workspace && !workspace.startsWith('ssh://')
        ? <iframe title={t(`隔离预览 ${file.path}`)} src={backend.officePreviewUrl(workspace, file.path)} sandbox=""
          className="min-h-0 w-full flex-1 border-0 bg-white" />
        : <>{fallback}</>}
    </div>;
  }
  if (!workspace || workspace.startsWith('ssh://')) {
    if (fallback !== undefined && fallback !== null) return <>{fallback}</>;
    return <p role="alert" className="m-0 p-4 text-[12px] text-danger">{t(`远程工作区不能读取原始字节。`)}</p>;
  }
  if (state.kind === 'loading') {
    const ratio = state.total > 0 ? state.loaded / state.total : 0;
    return <div className="flex min-h-0 flex-1 flex-col">
      {state.total > 0 && <ProgressBar value={ratio} label={t(`读取文件 ${Math.round(ratio * 100)}%（${(state.loaded / 1_048_576).toFixed(1)} / ${(state.total / 1_048_576).toFixed(1)} MB）`)} />}
      <LoadingIndicator label={t("正在读取文件…")} detail={state.total > 0 ? undefined : `${(state.loaded / 1_048_576).toFixed(1)} MB`} />
    </div>;
  }
  if (state.kind === 'failed') {
    return <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div role="alert" className="flex shrink-0 items-center gap-2 border-b border-line bg-warn-soft px-2.5 py-1.5 text-[11px] text-fg-2">
        <AlertTriangle size={12} className="shrink-0 text-warn" />
        <span className="min-w-0 flex-1 truncate">{t(`原生预览不可用：${state.message}；已保留隔离预览入口。`)}</span>
        <button type="button" onClick={() => { setState({ kind: 'loading', loaded: 0, total: 0 }); setAttempt((value) => value + 1); }}
          className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 hover:bg-hover"><RotateCcw size={11} />{t("重试")}</button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{fallback}</div>
    </div>;
  }
  return <DocumentPreview path={file.path} content={{ kind: 'bytes', data: state.data }}
    onCiteToChat={onCiteToChat} onOpenExternal={onOpenExternal} />;
}

function PdfHost(props: HostDocumentPreviewProps): ReactNode {
  return <NativeDocumentPreview {...props} kind="pdf" />;
}

function ExcelHost(props: HostDocumentPreviewProps): ReactNode {
  return <NativeDocumentPreview {...props} kind="excel" />;
}

function OfficeHost(props: HostDocumentPreviewProps): ReactNode {
  return <NativeDocumentPreview {...props} kind="office" />;
}

interface Registration {
  readonly id: string;
  readonly extensions: readonly string[];
  readonly renderer: (props: HostDocumentPreviewProps) => ReactNode;
}

const REGISTRATIONS: readonly Registration[] = [
  { id: FILES_PANEL_PDF_PREVIEW_ID, extensions: PDF_EXTENSIONS, renderer: PdfHost },
  { id: FILES_PANEL_EXCEL_PREVIEW_ID, extensions: EXCEL_EXTENSIONS, renderer: ExcelHost },
  { id: FILES_PANEL_OFFICE_PREVIEW_ID, extensions: OFFICE_EXTENSIONS, renderer: OfficeHost },
];

let references = 0;
let disposers: Array<() => void> = [];

/**
 * 注册面板的 PDF/表格/Office 原生预览；按引用计数成对注销。
 * @returns 注销函数。
 */
export function registerFilesPanelDocumentPreviews(): () => void {
  if (references === 0) {
    disposers = REGISTRATIONS.map((registration) => registerHostDocumentPreview({
      id: registration.id,
      extensions: registration.extensions,
      renderer: registration.renderer,
    }));
  }
  references += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    references -= 1;
    if (references === 0) {
      for (const dispose of disposers) dispose();
      disposers = [];
    }
  };
}

/** 引用回调类型别名，供 FilesPanel 使用。 */
export type FilesPanelCitationHandler = (citation: DocumentCitation) => void;