import { t } from '../../services/i18n';
import { ESCAPE_PRIORITY, registerEscapeHandler } from '../../ui/escapeLayers';
import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from 'react';
import { ChevronLeft, ChevronRight, Code2, Copy, Download, Eye, ExternalLink, File, Folder, FolderOpen, History, LoaderCircle, Quote, RefreshCw, RotateCcw, Search, X, ZoomIn, ZoomOut } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import type { WorkspaceEntry, WorkspaceFile, WorkspaceVersion } from '@atlas/backend-adapter';
import type { PlatformEditorId } from '../../../shared/ipc';
import type { AgentEvent } from '../../../types/runtime';
import { backend, useAtlasStore } from '../../store/useAtlasStore';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { Empty } from './Empty';
import FileHistoryMenu, { type ViewedVersion } from './FileHistoryMenu';
import { canPreviewDocument, DocumentPreview, useDocumentPreviewRegistryVersion } from './documentPreviewRegistry';
import { registerFilesPanelTextPreviews, type DocumentCitation } from './document-preview';
import { registerFilesPanelDocumentPreviews } from './document-preview/filesPanelDocuments';

const GIT: Record<string, { label: string; tone: string }> = {
  M: { label: 'M', tone: 'text-brand' }, A: { label: 'A', tone: 'text-ok' }, D: { label: 'D', tone: 'text-danger' }, '?': { label: 'U', tone: 'text-ok' },
};

/** SSE endpoint that reports workspace file changes to this panel. */
export const workspaceWatchUrl = (apiBaseUrl: string, workspace: string): string =>
  `${apiBaseUrl.replace(/\/+$/, '')}/api/workspace/watch?${new URLSearchParams({ root: workspace })}`;

/** Browse the conversation's working directory and read files without leaving Atlas. */
const PREVIEWABLE = /\.(html?|pdf|svg|png|jpe?g|gif|webp)$/i;
const IMAGE = /\.(png|jpe?g|gif|webp|svg)$/i;
const MARKDOWN = /\.(md|markdown)$/i;
const OFFICE = /\.(docx|xlsx|xls|pptx)$/i;
const XLSX = /\.(xlsx|xls)$/i;
const PDF = /\.pdf$/i;
const canPreview = canPreviewDocument;
const basename = (path: string) => path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
const absoluteWorkspacePath = (root: string, relative: string): string | null => {
  if (root.startsWith('ssh://') || relative.split(/[\\/]/).some((part) => part === '..')) return null;
  if (!relative) return root;
  const separator = root.includes('\\') ? '\\' : '/';
  const clean = relative.split(/[\\/]/).filter((part) => part && part !== '.').join(separator);
  return `${root.replace(/[\\/]+$/, '')}${separator}${clean}`;
};

/** Editors that can address a file on an SSH host; the backend only resolves these. */
export const REMOTE_EDITOR_IDS = ['vscode', 'cursor'] as const;
const LOCAL_EDITOR_IDS = ['vscode', 'cursor', 'zed', 'idea', 'pycharm'] as const;
export const EDITOR_LABELS: Record<string, string> = {
  vscode: 'VS Code', cursor: 'Cursor', zed: 'Zed', idea: 'IntelliJ IDEA', pycharm: 'PyCharm',
};

/** Right-click editor actions still make sense for ssh:// workspaces, but only remote-capable ones. */
export const editorMenuIds = (workspace: string): readonly PlatformEditorId[] =>
  workspace.startsWith('ssh://') ? REMOTE_EDITOR_IDS : LOCAL_EDITOR_IDS;

const SSH_WORKSPACE = /^ssh:\/\/([^/?#@:]+)(\/[^?#]*)$/;

/** Percent-encode one URI segment like the backend's urllib.parse.quote. */
const quoteUriPart = (value: string): string =>
  encodeURIComponent(value).replace(/[!'()*]/g, (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`);

/**
 * Build a VS Code Remote URI from an ssh:// alias workspace and a relative path.
 *
 * Returns null for unsupported editors or malformed/escaping paths so callers
 * fall back to the backend `/api/workspace/remote-editor` error.
 */
export function buildSshRemoteUri(
  workspace: string,
  relativePath: string,
  editor: PlatformEditorId = 'vscode',
): { host: string; remotePath: string; uri: string } | null {
  if (!(REMOTE_EDITOR_IDS as readonly string[]).includes(editor)) return null;
  const match = SSH_WORKSPACE.exec(workspace.trim());
  if (!match) return null;
  const host = match[1];
  let base = match[2];
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$/.test(host)) return null;
  try { base = decodeURIComponent(base); } catch { /* keep the raw spelling */ }
  if (base.split('/').some((part) => part === '..')) return null;
  const cleaned = relativePath.replace(/\\/g, '/');
  const segments = cleaned.split('/').filter((part) => part && part !== '.');
  if (cleaned.startsWith('/') || segments.includes('..')) return null;
  const remotePath = [base.replace(/\/+$/, '') || '/', ...segments].join('/').replace(/\/{2,}/g, '/');
  const encodedHost = quoteUriPart(host);
  const encodedPath = remotePath.split('/').map((part) => quoteUriPart(part)).join('/');
  const uri = editor === 'vscode'
    ? `vscode-remote://ssh-remote+${encodedHost}${encodedPath}`
    : `cursor://vscode-remote/ssh-remote+${encodedHost}${encodedPath}`;
  return { host, remotePath, uri };
}

export interface RemoteEditorTarget {
  kind: 'ssh-remote' | 'local';
  editor: string;
  editor_label?: string;
  workspace?: string;
  path?: string;
  host?: string | null;
  remote_path?: string | null;
  uri: string;
}

export const remoteEditorEndpoint = (apiBaseUrl: string): string =>
  `${apiBaseUrl.replace(/\/+$/, '')}/api/workspace/remote-editor`;

/** Ask the backend to resolve the canonical remote-editor target (host alias + remote path). */
export async function resolveRemoteEditorTarget(
  apiBaseUrl: string,
  workspace: string,
  path: string,
  editor: PlatformEditorId,
  fetchImpl: typeof fetch = fetch,
): Promise<RemoteEditorTarget> {
  const response = await fetchImpl(remoteEditorEndpoint(apiBaseUrl), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace, path, editor }),
  });
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json() as { detail?: unknown };
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      detail = `HTTP ${response.status}`;
    }
    throw new Error(detail || `HTTP ${response.status}`);
  }
  const target = await response.json() as RemoteEditorTarget;
  if (!target || typeof target.uri !== 'string' || !target.uri) throw new Error('远程编辑器返回的链接无效');
  return target;
}
type DiffLine = { kind: 'same' | 'add' | 'remove'; text: string };
function diffLines(before: string, after: string): { lines: DiffLine[]; truncated: boolean } {
  const oldLines = before.split('\n'); const newLines = after.split('\n');
  const truncated = oldLines.length > 600 || newLines.length > 600;
  const a = oldLines.slice(0, 600); const b = newLines.slice(0, 600);
  const width = b.length + 1; const table = new Uint16Array((a.length + 1) * width);
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) {
    table[i * width + j] = a[i] === b[j] ? table[(i + 1) * width + j + 1] + 1 : Math.max(table[(i + 1) * width + j], table[i * width + j + 1]);
  }
  const lines: DiffLine[] = []; let i = 0; let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { lines.push({ kind: 'same', text: a[i++] }); j++; }
    else if (table[(i + 1) * width + j] >= table[i * width + j + 1]) lines.push({ kind: 'remove', text: a[i++] });
    else lines.push({ kind: 'add', text: b[j++] });
  }
  while (i < a.length) lines.push({ kind: 'remove', text: a[i++] });
  while (j < b.length) lines.push({ kind: 'add', text: b[j++] });
  return { lines, truncated };
}

interface WorkbookSheet { name: string; html: string }
interface PresentationShape { id: string; name: string; text: string }
interface PresentationSlide { number: number; title: string; shapes: PresentationShape[] }

function presentationSlides(html: string): PresentationSlide[] {
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  return Array.from(parsed.querySelectorAll('section.slide')).map((section, index) => {
    const title = section.querySelector('h2')?.textContent?.trim() || `幻灯片 ${index + 1}`;
    const shapes: PresentationShape[] = [];
    const heading = section.querySelector('h2');
    if (heading?.dataset.shapeId) shapes.push({ id: heading.dataset.shapeId, name: '标题', text: title });
    section.querySelectorAll(':scope > div[data-shape-id]').forEach((element) => {
      const id = element.getAttribute('data-shape-id') ?? '';
      const name = element.getAttribute('data-shape-name') ?? `元素 ${id}`;
      const text = Array.from(element.querySelectorAll('p')).map((paragraph) => paragraph.textContent?.trim() ?? '').filter(Boolean).join('\n');
      shapes.push({ id, name, text: text || (element.querySelector('img') ? t("图片") : name) });
    });
    return { number: index + 1, title, shapes };
  });
}

/** Keep the generated workbook preview's known table structure and discard every attribute/tag. */
function workbookSheets(html: string): WorkbookSheet[] {
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  const allowed = new Set(['SECTION', 'H2', 'TABLE', 'TBODY', 'TR', 'TD']);
  const safeMarkup = (node: Node): string => {
    if (node.nodeType === Node.TEXT_NODE) return (node.textContent ?? '').replace(/[&<>"']/g, (char) => {
      if (char === '&') return '&amp;'; if (char === '<') return '&lt;'; if (char === '>') return '&gt;';
      return char === '"' ? '&quot;' : '&#39;';
    });
    if (!(node instanceof Element) || !allowed.has(node.tagName)) return '';
    const children = Array.from(node.childNodes).map(safeMarkup).join('');
    return `<${node.tagName.toLowerCase()}>${children}</${node.tagName.toLowerCase()}>`;
  };
  return Array.from(parsed.body.children).filter((node) => node.tagName === 'SECTION').map((section, index) => ({
    name: section.querySelector('h2')?.textContent?.trim() || `Sheet ${index + 1}`,
    html: safeMarkup(section),
  }));
}

/** 相对路径的全部祖先目录(不含文件本身),如 `a/b/c.ts` → `['a', 'a/b']`。 */
export const ancestorPaths = (file: string): string[] => {
  const segments = file.split('/').filter(Boolean);
  segments.pop();
  const out: string[] = [];
  let current = '';
  for (const segment of segments) { current = current ? `${current}/${segment}` : segment; out.push(current); }
  return out;
};

/** Compress already-loaded one-child directory chains, keeping the real leaf path. */
export const collapsedDirectoryChain = (entry: WorkspaceEntry, dirs: Record<string, WorkspaceEntry[]>): WorkspaceEntry[] => {
  if (entry.type !== 'dir') return [entry];
  const chain = [entry];
  let cursor = entry;
  while (true) {
    const children = dirs[cursor.path] ?? [];
    if (children.length !== 1 || children[0].type !== 'dir') break;
    cursor = children[0];
    chain.push(cursor);
  }
  return chain;
}

export default function FilesPanel({ workspace, onChooseWorkspace, refreshKey, onPreview, runEvents = [], onShowChanges, previewOnly = false, previewPath = '', initialFilePath = '', onCiteToChat, onToast }: {
  workspace?: string | null; onChooseWorkspace: () => void; refreshKey: string; onPreview: (url: string) => void;
  runEvents?: AgentEvent[]; onShowChanges?: () => void;
  previewOnly?: boolean; previewPath?: string; initialFilePath?: string;
  /** 一键引用到对话；不传就不显示引用按钮。 */
  onCiteToChat?: (citation: DocumentCitation) => void;
  /** 打开方式与编辑器动作的结果提示；不传只保留面板内错误行。 */
  onToast?: (text: string) => void;
}) {
  useDocumentPreviewRegistryVersion();
  // Phase 1 文本预览 + Phase 2 PDF/表格/Office 原生预览；按引用计数注册，StrictMode 安全。
  useEffect(() => {
    const releaseText = registerFilesPanelTextPreviews();
    const releaseDocuments = registerFilesPanelDocumentPreviews();
    return () => { releaseDocuments(); releaseText(); };
  }, []);
  const [dirs, setDirs] = useState<Record<string, WorkspaceEntry[]>>({});
  const workspaceRef = useRef(workspace);
  workspaceRef.current = workspace;
  const [expanded, setExpanded] = useState<string[]>([]);
  const [watchState, setWatchState] = useState<'off' | 'connecting' | 'live' | 'reconnecting' | 'polling'>('off');
  const expandedRef = useRef(expanded);
  expandedRef.current = expanded;
  const [loading, setLoading] = useState<string[]>([]);
  const [fileQuery, setFileQuery] = useState('');
  const [showRunFiles, setShowRunFiles] = useState(false);
  const [searchResults, setSearchResults] = useState<Array<{ path: string; name: string; type: string }>>([]);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState('');
  const [selected, setSelected] = useState('');
  const selectedRef = useRef('');
  selectedRef.current = selected;
  const [file, setFile] = useState<WorkspaceFile | null>(null);
  const [draft, setDraft] = useState('');
  const [editing, setEditing] = useState(false);
  const editingRef = useRef(false);
  editingRef.current = editing;
  const [saving, setSaving] = useState(false);
  const [saveConflict, setSaveConflict] = useState(false);
  const [wrapCode, setWrapCode] = useState(true);
  const [codeFontSize, setCodeFontSize] = useState(11.5);
  const [error, setError] = useState('');
  const [mode, setMode] = useState<'preview' | 'code'>('preview');
  const [version, setVersion] = useState<ViewedVersion | null>(null);
  const [reloads, setReloads] = useState(0);
  const [tabs, setTabs] = useState<string[]>([]);
  const [previewHistory, setPreviewHistory] = useState<string[]>([]);
  const [previewHistoryIndex, setPreviewHistoryIndex] = useState(-1);
  const [recentlyClosed, setRecentlyClosed] = useState<string[]>([]);
  const [showClosedTabs, setShowClosedTabs] = useState(false);
  const [contextMenu, setContextMenu] = useState<{ x: number; y: number; path: string; directory: boolean } | null>(null);
  const [historyDialogPath, setHistoryDialogPath] = useState<string | null>(null);
  const [historyVersions, setHistoryVersions] = useState<WorkspaceVersion[] | null>(null);
  const [showVersionDiff, setShowVersionDiff] = useState(false);
  const [lightbox, setLightbox] = useState(false);
  const [imageZoom, setImageZoom] = useState(100);
  const [pdfError, setPdfError] = useState('');
  const [sheets, setSheets] = useState<WorkbookSheet[]>([]);
  const [sheetIndex, setSheetIndex] = useState(0);
  const [workbookError, setWorkbookError] = useState('');
  const [workbookLoading, setWorkbookLoading] = useState(false);
  const [slides, setSlides] = useState<PresentationSlide[]>([]);
  const [presentationError, setPresentationError] = useState('');
  const [sandboxStatus, setSandboxStatus] = useState('');
  const [sandboxEnabled, setSandboxEnabled] = useState(false);
  const [sandboxBusy, setSandboxBusy] = useState(false);
  const [sandboxResult, setSandboxResult] = useState('');
  const [presentationLoading, setPresentationLoading] = useState(false);
  // C6R: 订阅内部「打开文件」请求；定位行列并滚动到对应代码位置。
  const openRequest = useAtlasStore((state) => state.fileOpenRequest);
  const [highlightLine, setHighlightLine] = useState<number | null>(null);
  const [highlightRanges, setHighlightRanges] = useState<Array<{ start: number; end: number }>>([]);
  const [highlightColumn, setHighlightColumn] = useState<number | null>(null);
  const codeRef = useRef<HTMLPreElement | null>(null);
  const contextMenuRef = useRef<HTMLDivElement | null>(null);

  const load = useCallback(async (path: string) => {
    if (!workspace) return;
    setLoading((current) => [...current, path]);
    try {
      const entries = await backend.getWorkspaceTree(workspace, path);
      if (workspaceRef.current !== workspace) return;
      setDirs((current) => ({ ...current, [path]: [...entries].sort((a, b) => a.type === b.type ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1) }));
      setError('');
    } catch (exc) { if (workspaceRef.current === workspace) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (workspaceRef.current === workspace) setLoading((current) => current.filter((item) => item !== path)); }
  }, [workspace]);

  // A new directory or a finished run: reload the open folders so new files and git marks show up.
  useEffect(() => {
    setDirs({});
    if (!workspace) return;
    void load('');
    expanded.forEach((path) => void load(path));
  }, [workspace, refreshKey, load]);
  // Live tree refresh: the backend polls the workspace and streams debounced
  // create/modify/delete/rename events. Bursts are coalesced once more here,
  // and a removed/renamed file cannot keep showing stale content in a tab.
  useEffect(() => {
    setWatchState('off');
    if (!workspace) return;
    let disposed = false;
    let timer = 0;
    let interval = 0;
    let source: EventSource | null = null;
    const refresh = (payload?: { type?: string; path?: string; old_path?: string }) => {
      if (disposed || workspaceRef.current !== workspace) return;
      const type = payload?.type ?? '';
      const path = payload?.path ?? '';
      const oldPath = payload?.old_path ?? '';
      const selectedPath = selectedRef.current;
      if (type === 'delete' && path && selectedPath === path) {
        setSelected('');
        setFile(null);
        setTabs((current) => current.filter((item) => item !== path));
      } else if (type === 'rename' && oldPath && path && selectedPath === oldPath) {
        setSelected(path);
        setFile(null);
        setTabs((current) => current.map((item) => (item === oldPath ? path : item)));
      }
      if (timer) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = 0;
        if (disposed || workspaceRef.current !== workspace) return;
        if (!previewOnly) {
          void load('');
          expandedRef.current.forEach((dir) => void load(dir));
        }
        if (!editingRef.current) setReloads((value) => value + 1);
      }, 180);
    };
    const onMessage = (event: Event) => {
      let payload: { type?: string; path?: string; old_path?: string } | undefined;
      try { payload = JSON.parse((event as MessageEvent).data) as typeof payload; } catch { /* refresh without a path */ }
      refresh(payload);
    };
    if (typeof EventSource === 'undefined') {
      // Old webviews without EventSource still get periodic refreshes.
      setWatchState('polling');
      interval = window.setInterval(() => refresh(), 5000);
    } else {
      setWatchState('connecting');
      source = new EventSource(workspaceWatchUrl(backend.apiBaseUrl, workspace));
      source.onopen = () => { if (!disposed) setWatchState('live'); };
      source.onerror = () => { if (!disposed) setWatchState('reconnecting'); };
      for (const type of ['create', 'modify', 'delete', 'rename', 'overflow'] as const) {
        source.addEventListener(type, onMessage);
      }
    }
    return () => {
      disposed = true;
      if (timer) window.clearTimeout(timer);
      if (interval) window.clearInterval(interval);
      source?.close();
    };
  }, [workspace, load, previewOnly]);
  useEffect(() => {
    setExpanded([]); setSelected(''); setFile(null); setDraft(''); setEditing(false); setSaveConflict(false); setTabs([]); setRecentlyClosed([]); setShowClosedTabs(false); setPreviewHistory([]); setPreviewHistoryIndex(-1);
    setLoading([]);
    setFileQuery(''); setSearchResults([]); setSearchError('');
    setContextMenu(null); setLightbox(false); setPdfError('');
  }, [workspace]);
  // 手动浏览选中（树节点、关闭）时重置显示方式/版本/行定位；「打开文件」请求不经过这里，
  // 否则它触发的 selected 变化会在下一个 commit 把刚设置的定位清掉。
  const selectFile = (path: string, recordPreviewHistory = true) => {
    setSelected(path);
    if (path) {
      setTabs((current) => current.includes(path) ? current : [...current, path]);
      setRecentlyClosed((current) => current.filter((item) => item !== path));
      if (previewOnly && recordPreviewHistory) {
        setPreviewHistory((current) => {
          const next = [...current.slice(0, previewHistoryIndex + 1), path];
          setPreviewHistoryIndex(next.length - 1);
          return next;
        });
      }
    }
    setFile((current) => current?.path === path ? current : null);
    setMode('preview'); setVersion(null); setShowVersionDiff(false); setHighlightLine(null); setHighlightColumn(null); setHighlightRanges([]); setPdfError(''); setLightbox(false); setError('');
  };
  const movePreviewHistory = (direction: -1 | 1) => {
    const nextIndex = previewHistoryIndex + direction;
    const nextPath = previewHistory[nextIndex];
    if (!nextPath) return;
    setPreviewHistoryIndex(nextIndex);
    selectFile(nextPath, false);
  };
  useEffect(() => {
    const path = previewOnly ? previewPath : initialFilePath;
    if (!path || !workspace) return;
    selectFile(path);
    if (!previewOnly) {
      const parents = ancestorPaths(path);
      setExpanded(parents);
      parents.forEach((parent) => void load(parent));
    }
  }, [previewOnly, previewPath, initialFilePath, workspace]);
  const closeFileTab = (path: string) => {
    setRecentlyClosed((current) => [path, ...current.filter((item) => item !== path)].slice(0, 10));
    const index = tabs.indexOf(path);
    const next = tabs.filter((item) => item !== path);
    setTabs(next);
    if (selected === path) {
      setSelected(next[Math.min(index, next.length - 1)] ?? '');
      setFile(null); setVersion(null); setHighlightLine(null); setHighlightColumn(null); setMode('preview');
    }
  };
  const openContextMenu = (event: MouseEvent, path: string, directory = false) => {
    event.preventDefault();
    setContextMenu({ x: Math.max(8, Math.min(event.clientX, window.innerWidth - 240)), y: Math.max(8, Math.min(event.clientY, window.innerHeight - 180)), path, directory });
  };
  const openExternal = async (path: string) => {
    const full = workspace ? absoluteWorkspacePath(workspace, path) : null;
    if (!window.atlasDesktop?.openPath || !full) {
      setError(t("当前环境不能安全地把这个工作区文件交给本机程序打开。"));
      return;
    }
    try {
      const result = await window.atlasDesktop.openPath(full);
      if (result !== 'opened' && result !== 'revealed') {
        setError(t(`打不开：${result}`));
        onToast?.(`打不开 ${path}：${result}`);
      } else {
        setError('');
        onToast?.(result === 'revealed' ? `已在资源管理器中显示 ${path}` : `已用外部程序打开 ${path}`);
      }
    } catch (exc) {
      const message = exc instanceof Error ? exc.message : String(exc);
      setError(message);
      onToast?.(`打开 ${path} 失败：${message}`);
    }
  };
  const openInEditor = async (path: string, editor: PlatformEditorId) => {
    if (!workspace || !window.atlasDesktop?.openFileInEditor) return;
    try {
      if (workspace.startsWith('ssh://')) {
        if (!(REMOTE_EDITOR_IDS as readonly string[]).includes(editor)) {
          throw new Error(t("这个编辑器不支持通过 SSH Remote 打开远端文件"));
        }
        let target: RemoteEditorTarget;
        try {
          target = await resolveRemoteEditorTarget(backend.apiBaseUrl, workspace, path, editor);
        } catch (error) {
          const fallback = buildSshRemoteUri(workspace, path, editor);
          if (!fallback) throw error;
          target = { kind: 'ssh-remote', editor, uri: fallback.uri };
        }
        if (target.kind !== 'ssh-remote' || !target.uri) throw new Error(t("后端没有返回可用的远程编辑器链接"));
        await window.atlasDesktop.openFileInEditor(editor, workspace, path, target.uri);
        setError('');
        onToast?.(`已通过 SSH Remote 在编辑器中打开 ${path}`);
        return;
      }
      const full = absoluteWorkspacePath(workspace, path);
      if (!full) return;
      await window.atlasDesktop.openFileInEditor(editor, workspace, full);
      setError('');
      onToast?.(`已在编辑器中打开 ${path}`);
    } catch (exc) {
      const message = exc instanceof Error ? exc.message : String(exc);
      setError(message);
      onToast?.(`在编辑器中打开 ${path} 失败：${message}`);
    }
  };
  const copyPath = async (path: string, absolute = false) => {
    const value = absolute && workspace ? absoluteWorkspacePath(workspace, path) ?? path : path;
    try { await navigator.clipboard.writeText(value); setError(''); }
    catch (exc) { setError(t(`复制路径失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const copyFileContent = async (path: string) => {
    if (!workspace || contextMenu?.directory) return;
    try {
      const result = await backend.getWorkspaceFile(workspace, path);
      if (result.binary) throw new Error(t("二进制文件没有可复制的文本内容"));
      await navigator.clipboard.writeText(result.content);
      setError(t("已复制文件内容"));
    } catch (exc) { setError(t(`复制文件内容失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const revealInFolder = async (path: string, directory = false) => {
    if (!window.atlasDesktop?.openPath || !workspace) return;
    const parent = directory ? path : path.replace(/\\/g, '/').split('/').slice(0, -1).join('/');
    const full = absoluteWorkspacePath(workspace, parent);
    if (!full) return;
    try {
      const result = await window.atlasDesktop.openPath(full);
      if (result !== 'opened' && result !== 'revealed') setError(t(`打不开文件夹：${result}`));
      else setError('');
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const downloadFile = async (path: string) => {
    if (!workspace) return;
    try {
      const response = await fetch(backend.rawFileUrl(workspace, path));
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const url = URL.createObjectURL(await response.blob());
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = basename(path);
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (exc) { setError(t(`下载失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const saveDraft = async () => {
    if (!workspace || !file?.sha256 || !editing || saving) return;
    setSaving(true); setSaveConflict(false);
    try {
      await backend.saveWorkspaceFile(workspace, file.path, draft, file.sha256);
      const saved = await backend.getWorkspaceFile(workspace, file.path);
      setFile(saved); setDraft(saved.content); setEditing(false); setError('');
    } catch (exc) {
      const message = exc instanceof Error ? exc.message : String(exc);
      if (/changed on disk|磁盘上更改/i.test(message)) setSaveConflict(true);
      else setError(t(`保存失败：${message}`));
    } finally { setSaving(false); }
  };
  const reloadAfterConflict = async () => {
    if (!workspace || !file) return;
    try {
      const fresh = await backend.getWorkspaceFile(workspace, file.path);
      setFile(fresh); setDraft(fresh.content); setEditing(false); setSaveConflict(false); setError('');
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const addFileToContext = (path: string) => {
    window.dispatchEvent(new CustomEvent('atlas:add-context-file', { detail: { path } }));
  };
  const reorderTab = (source: string, target: string) => {
    if (!source || source === target) return;
    setTabs((current) => {
      const from = current.indexOf(source); const to = current.indexOf(target);
      if (from < 0 || to < 0) return current;
      const next = [...current]; next.splice(from, 1); next.splice(to, 0, source); return next;
    });
  };
  // C6R: 消费内部「打开文件」请求:展开父目录、选中文件、切源码视图并定位行。
  useEffect(() => {
    if (!openRequest || !workspace) return;
    for (const dir of ancestorPaths(openRequest.file)) {
      setExpanded((current) => current.includes(dir) ? current : [...current, dir]);
      if (!dirs[dir]) void load(dir);
    }
    setSelected(openRequest.file);
    setTabs((current) => current.includes(openRequest.file) ? current : [...current, openRequest.file]);
    setFile((current) => current?.path === openRequest.file ? current : null);
    setVersion(null);
    setMode(previewOnly ? 'preview' : 'code');
    setHighlightLine(openRequest.line);
    setHighlightColumn(openRequest.column);
  }, [openRequest]);
  useEffect(() => {
    const onRanges = (event: Event) => {
      const detail = (event as CustomEvent<{ file?: string; ranges?: Array<{ start: number; end: number }> }>).detail;
      if (!detail?.file || !Array.isArray(detail.ranges)) return;
      const target = detail.file.replace(/\\/g, '/').replace(/^\.\//, '');
      const current = (openRequest?.file ?? selected).replace(/\\/g, '/').replace(/^\.\//, '');
      if (target !== current) return;
      const ranges = detail.ranges.filter((range) => Number.isInteger(range.start) && Number.isInteger(range.end)
        && range.start > 0 && range.end >= range.start);
      if (!ranges.length) return;
      setHighlightRanges(ranges);
      setHighlightLine(ranges[0].start);
      setHighlightColumn(null);
      setMode(previewOnly ? 'preview' : 'code');
    };
    window.addEventListener('atlas:file-open-ranges', onRanges);
    return () => window.removeEventListener('atlas:file-open-ranges', onRanges);
  }, [openRequest, selected, previewOnly]);
  // 定位请求的行列：先垂直居中，再水平滚动到目标字符。
  useEffect(() => {
    if (!highlightLine) return;
    const line = codeRef.current?.querySelector<HTMLElement>(`[data-line="${highlightLine}"]`);
    const column = codeRef.current?.querySelector<HTMLElement>('[data-column-target]');
    (column ?? line)?.scrollIntoView({ block: 'center', inline: column ? 'center' : 'nearest' });
  }, [file, highlightLine, highlightColumn]);

  useEffect(() => {
    if (!workspace || !selected) { setFile(null); return; }
    let stale = false;
    backend.getWorkspaceFile(workspace, selected).then((result) => { if (!stale) { setFile(result); setDraft(result.content); setEditing(false); setSaveConflict(false); } })
      .catch((exc) => { if (!stale) setError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { stale = true; };
  }, [workspace, selected, refreshKey, reloads]);

  useEffect(() => {
    if (!contextMenu) return;
    const dismiss = (event: PointerEvent) => { if (!contextMenuRef.current?.contains(event.target as Node)) setContextMenu(null); };
    const unregisterEscape = registerEscapeHandler('files-context-menu', ESCAPE_PRIORITY.overlay, () => setContextMenu(null));
    document.addEventListener('pointerdown', dismiss);
    contextMenuRef.current?.querySelector<HTMLButtonElement>('button')?.focus();
    return () => { document.removeEventListener('pointerdown', dismiss); unregisterEscape(); };
  }, [contextMenu]);

  useEffect(() => {
    let stale = false;
    fetch(`${backend.apiBaseUrl}/api/workspace/sandbox/status`).then((response) => response.json()).then((result: { message?: string; enabled?: boolean }) => {
      if (!stale) { setSandboxStatus(result.message ?? '无法读取 Windows Sandbox 状态。'); setSandboxEnabled(Boolean(result.enabled)); }
    }).catch(() => { if (!stale) setSandboxStatus('无法读取 Windows Sandbox 状态。'); });
    return () => { stale = true; };
  }, []);

  const runSandboxPreview = async () => {
    if (!file || !sandboxEnabled) return;
    setSandboxBusy(true); setError('');
    try {
      const started = await fetch(`${backend.apiBaseUrl}/api/workspace/sandbox/preview`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ root: workspace, path: file.path }),
      });
      const job = await started.json() as { id?: string; detail?: string };
      if (!started.ok || !job.id) throw new Error(job.detail ?? t("无法启动 Windows Sandbox。"));
      const deadline = Date.now() + 180_000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
        const response = await fetch(`${backend.apiBaseUrl}/api/workspace/sandbox/preview/${encodeURIComponent(job.id)}`);
        const result = await response.json() as { status?: string; html?: string; detail?: string };
        if (!response.ok) throw new Error(result.detail ?? t("Windows Sandbox 渲染失败。"));
        if (result.status === 'complete' && result.html) { setSandboxResult(result.html); return; }
      }
      throw new Error(t("Windows Sandbox 渲染超时；可继续使用独立子进程预览。"));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setSandboxBusy(false); }
  };

  useEffect(() => {
    if (!workspace || !selected || !XLSX.test(selected) || mode !== 'preview' || version) {
      setSheets([]); setWorkbookError(''); setWorkbookLoading(false); setSheetIndex(0);
      return;
    }
    let stale = false;
    const controller = new AbortController();
    setSheets([]); setWorkbookError(''); setWorkbookLoading(true); setSheetIndex(0);
    fetch(backend.officePreviewUrl(workspace, selected), { signal: controller.signal }).then(async (response) => {
      if (!response.ok) {
        const tooLarge = response.status === 413;
        let detail = '';
        try { detail = ((await response.json()) as { detail?: string }).detail ?? ''; } catch { /* non-JSON error body */ }
        throw new Error(tooLarge ? t("这个工作簿超过 10 MB 的预览上限。") : detail || t(`工作簿预览失败（HTTP ${response.status}）。`));
      }
      const parsed = workbookSheets(await response.text());
      if (!parsed.length) throw new Error(t("预览里没有可读取的工作表。"));
      if (!stale) setSheets(parsed);
    }).catch((exc) => {
      if (!stale && !(exc instanceof DOMException && exc.name === 'AbortError')) setWorkbookError(exc instanceof Error ? exc.message : String(exc));
    }).finally(() => { if (!stale) setWorkbookLoading(false); });
    return () => { stale = true; controller.abort(); };
  }, [workspace, selected, mode, version, refreshKey, reloads]);

  useEffect(() => {
    if (!workspace || !selected || !/\.pptx$/i.test(selected) || mode !== 'preview' || version) {
      setSlides([]); setPresentationError(''); setPresentationLoading(false); return;
    }
    let stale = false;
    const controller = new AbortController();
    setSlides([]); setPresentationError(''); setPresentationLoading(true);
    fetch(backend.officePreviewUrl(workspace, selected), { signal: controller.signal }).then(async (response) => {
      if (!response.ok) throw new Error(response.status === 413 ? t("这个演示文稿超过 10 MB 的预览上限。") : t(`PPT 预览失败（HTTP ${response.status}）。`));
      const parsed = presentationSlides(await response.text());
      if (!parsed.length) throw new Error(t("演示文稿里没有可读取的幻灯片。"));
      if (!stale) setSlides(parsed);
    }).catch((exc) => {
      if (!stale && !(exc instanceof DOMException && exc.name === 'AbortError')) setPresentationError(exc instanceof Error ? exc.message : String(exc));
    }).finally(() => { if (!stale) setPresentationLoading(false); });
    return () => { stale = true; controller.abort(); };
  }, [workspace, selected, mode, version, refreshKey, reloads]);

  useEffect(() => {
    const query = fileQuery.trim();
    if (!workspace || !query) { setSearchResults([]); setSearchError(''); setSearching(false); return; }
    let stale = false;
    setSearchResults([]);
    const timer = window.setTimeout(() => {
      setSearching(true); setSearchError('');
      backend.searchWorkspace(workspace, query, 100).then((items) => { if (!stale) setSearchResults(items); })
        .catch((exc) => { if (!stale) { setSearchResults([]); setSearchError(exc instanceof Error ? exc.message : String(exc)); } })
        .finally(() => { if (!stale) setSearching(false); });
    }, 180);
    return () => { stale = true; window.clearTimeout(timer); };
  }, [workspace, fileQuery]);

  useEffect(() => {
    if (!lightbox) return;
    return registerEscapeHandler('files-lightbox', ESCAPE_PRIORITY.overlay, () => setLightbox(false));
  }, [lightbox]);

  if (!workspace) return <Empty title={t("还没有选工作目录")} body={t("选一个文件夹，Atlas 的命令和文件操作都会在里面进行，这里也能直接浏览。")}
    icon={<FolderOpen size={22} />} action={<Button variant="primary" onClick={onChooseWorkspace}><FolderOpen />{t("选择文件夹")}</Button>} />;

  const toggle = (entry: WorkspaceEntry, chain = [entry]) => {
    if (entry.type === 'file') { selectFile(entry.path); return; }
    const paths = chain.map((item) => item.path);
    if (paths.some((item) => expanded.includes(item))) {
      setExpanded((current) => current.filter((item) => !paths.includes(item)));
      return;
    }
    setExpanded((current) => [...new Set([...current, ...paths])]);
    chain.forEach((item) => { if (!dirs[item.path]) void load(item.path); });
  };
  const rows = (path: string, depth: number): JSX.Element[] => (dirs[path] ?? []).flatMap((entry) => {
    const chain = collapsedDirectoryChain(entry, dirs);
    const displayEntry = chain.at(-1) ?? entry;
    const chainPaths = chain.map((item) => item.path);
    const open = chainPaths.some((item) => expanded.includes(item));
    const git = entry.git ? GIT[entry.git] ?? { label: entry.git, tone: 'text-fg-3' } : null;
    const row = <button key={entry.path} role="treeitem" aria-level={depth + 1} aria-selected={selected === displayEntry.path}
      aria-expanded={entry.type === 'dir' ? open : undefined} onContextMenu={(event) => openContextMenu(event, displayEntry.path, entry.type === 'dir')}
      onClick={() => toggle(displayEntry, chain)} title={displayEntry.path}
      className={cn('flex w-full items-center gap-1.5 rounded-md py-[3px] pr-2 text-left text-[12.5px] hover:bg-hover', selected === displayEntry.path ? 'bg-selected text-fg' : 'text-fg-2')}
      style={{ paddingLeft: 6 + depth * 14 }}>
      {entry.type === 'dir'
        ? <><ChevronRight size={12} className={cn('shrink-0 text-fg-3 transition-transform', open && 'rotate-90')} />{open ? <FolderOpen size={14} className="shrink-0 text-brand" /> : <Folder size={14} className="shrink-0 text-brand" />}</>
        : <><span className="w-3 shrink-0" /><File size={14} className="shrink-0 text-fg-3" /></>}
      <span className="min-w-0 flex-1 truncate">{chain.length > 1 ? chain.map((item) => item.name).join('/') : entry.name}</span>
      {chain.some((item) => loading.includes(item.path)) && <LoaderCircle size={12} className="spin shrink-0 text-fg-3" />}
      {git && <span className={cn('shrink-0 font-mono text-[11px]', git.tone)}>{git.label}</span>}
    </button>;
    return open ? [row, ...rows(displayEntry.path, depth + chain.length)] : [row];
  });

  const restore = async () => {
    if (!workspace || !file || !version) return;
    try { await backend.restoreVersion(workspace, file.path, version.id); setVersion(null); setReloads((value) => value + 1); setError(''); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const restoreHistoryVersion = async (versionId: string) => {
    if (!workspace || !file) return;
    try { await backend.restoreVersion(workspace, file.path, versionId); setVersion(null); setReloads((value) => value + 1); setError(t("已还原；当前内容的快照已保存，可在历史版本中撤销")); }
    catch (exc) { setError(t(`还原失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const openTreeHistory = async (path: string) => {
    setHistoryDialogPath(path); setHistoryVersions(null); setContextMenu(null);
    try { setHistoryVersions(await backend.getFileHistory(workspace, path)); }
    catch (exc) { setHistoryVersions([]); setError(t(`读取 ${path} 的历史版本失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const viewTreeVersion = async (path: string, item: WorkspaceVersion) => {
    try {
      const [oldFile, currentFile] = await Promise.all([backend.getVersionContent(workspace, path, item.id), backend.getWorkspaceFile(workspace, path)]);
      setSelected(path); setFile(currentFile); setDraft(currentFile.content); setEditing(false); setMode('code');
      setVersion({ id: item.id, label: `${new Date(item.created_at).toLocaleString('zh-CN')} ${item.source === 'git' ? t("的提交") : t("改动前")}`, file: oldFile });
      setShowVersionDiff(true); setHistoryDialogPath(null); setError('');
    } catch (exc) { setError(t(`读取历史版本失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  const restoreTreeVersion = async (path: string, item: WorkspaceVersion) => {
    try { await backend.restoreVersion(workspace, path, item.id); setHistoryDialogPath(null); setVersion(null); setReloads((value) => value + 1); setError(t("已还原；恢复前内容已另存为历史版本")); }
    catch (exc) { setError(t(`恢复文件失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
  };
  // An earlier version only has its text; previews that load the file by URL would show the current one.
  const shown = version?.file ?? file;
  const previewing = Boolean(shown && canPreview(shown.path) && mode === 'preview' && (!version || MARKDOWN.test(shown.path)));
  const runFiles = useMemo(() => {
    const found = new Set<string>();
    const visit = (value: unknown) => {
      if (typeof value === 'string') {
        if (value.trimStart().startsWith('{')) { try { visit(JSON.parse(value) as unknown); } catch { /* plain text */ } }
        return;
      }
      if (!value || typeof value !== 'object') return;
      for (const [key, item] of Object.entries(value)) {
        if (/^(path|file|file_path|filepath)$/i.test(key) && typeof item === 'string' && !item.startsWith('http')) found.add(item.replace(/\\/g, '/'));
        else visit(item);
      }
    };
    for (const event of runEvents) if (event.type === 'tool.started' || event.type === 'tool.completed') visit(event.data);
    return [...found].sort((a, b) => a.localeCompare(b));
  }, [runEvents]);

  return <div className="flex h-full min-h-0 flex-col gap-3" data-workspace-watch={watchState}>
    {!previewOnly && <div className="flex items-center gap-2">
      <button onClick={onChooseWorkspace} title={t(`${workspace}（点击更换）`)} className="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1 text-left text-[12.5px] text-fg-2 hover:bg-hover">
        <FolderOpen size={14} className="shrink-0 text-brand" /><span className="truncate">{workspace}</span>
      </button>
      <button aria-label={t("刷新文件")} onClick={() => { void load(''); expanded.forEach((path) => void load(path)); }} className="grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><RefreshCw size={13} /></button>
    </div>}
    {!previewOnly && <div className="flex items-center gap-2 rounded-lg border border-line bg-sunken px-2">
      <Search size={13} className="shrink-0 text-fg-3" />
      <input type="search" value={fileQuery} onChange={(event) => setFileQuery(event.target.value)} aria-label={t("搜索工作区文件名")} placeholder={t("搜索文件名…")}
        className="min-w-0 flex-1 bg-transparent py-1.5 text-[12px] text-fg outline-none placeholder:text-fg-3" />
      {searching && <LoaderCircle size={13} aria-label={t("正在搜索")} className="spin shrink-0 text-fg-3" />}
      {fileQuery && <button type="button" aria-label={t("清除文件搜索")} onClick={() => setFileQuery('')} className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>}
    </div>}
    {!previewOnly && runEvents.length > 0 && <div className="rounded-lg border border-line bg-surface">
      <button type="button" aria-expanded={showRunFiles} onClick={() => setShowRunFiles((value) => !value)} className="flex w-full items-center gap-2 px-2.5 py-2 text-left text-[12px] text-fg-2 hover:bg-hover"><span className="flex-1">{t(`本会话访问的文件`)}</span><span className="text-fg-3">{runFiles.length}</span><ChevronRight size={13} className={cn('transition-transform', showRunFiles && 'rotate-90')} /></button>
      {showRunFiles && <div className="max-h-36 overflow-auto border-t border-line p-1">{runFiles.length ? runFiles.map((path) => <div key={path} className="flex items-center gap-1"><button type="button" title={path} onClick={() => selectFile(path)} className="min-w-0 flex-1 truncate rounded px-2 py-1 text-left text-[11.5px] text-fg-2 hover:bg-hover">{path}</button><button type="button" onClick={onShowChanges} className="shrink-0 rounded px-2 py-1 text-[10.5px] text-brand hover:bg-hover">{t(`查看 diff`)}</button></div>) : <p className="m-0 px-2 py-2 text-[11px] text-fg-3">{t(`当前运行记录里没有文件访问事件。`)}</p>}</div>}
    </div>}
    {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{error}</p>}
    {searchError && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">{t(`文件搜索失败：${searchError}`)}</p>}
    {!previewOnly && <div className={cn('min-h-0 overflow-auto', file ? 'max-h-[42%] shrink-0' : 'flex-1')} role={fileQuery.trim() ? 'listbox' : 'tree'} aria-label={fileQuery.trim() ? '文件搜索结果' : '工作目录文件'}>
      {fileQuery.trim() ? <>
        {searching && !searchResults.length ? <p role="status" className="py-5 text-center text-[12px] text-fg-3">{t(`正在搜索工作区…`)}</p>
          : searchResults.length ? searchResults.map((item) => <button key={item.path} type="button" role="option" aria-selected={selected === item.path} title={item.path}
            onContextMenu={(event) => openContextMenu(event, item.path)}
            onClick={() => selectFile(item.path)} className={cn('flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12px] hover:bg-hover', selected === item.path ? 'bg-selected text-fg' : 'text-fg-2')}>
            <File size={13} className="shrink-0 text-fg-3" /><span className="min-w-0 flex-1 truncate">{item.path}</span>
          </button>)
            : <p className="py-5 text-center text-[12px] text-fg-3">{t(`没有匹配的文件名。`)}</p>}
        {searchResults.length >= 100 && <p className="m-0 px-2 py-1 text-[10.5px] text-fg-3">{t(`只显示前 100 个结果，请加长搜索词缩小范围。`)}</p>}
      </> : <>
        {dirs[''] ? rows('', 0) : <p className="py-6 text-center text-[13px] text-fg-3">{t(`正在读取目录…`)}</p>}
        {dirs[''] && !dirs[''].length && <p className="py-6 text-center text-[13px] text-fg-3">{t(`这个文件夹是空的。`)}</p>}
      </>}
    </div>}
    {!previewOnly && (tabs.length > 0 || recentlyClosed.length > 0) && <div className="relative flex min-h-8 items-center gap-1 border-b border-line">
      <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto" role="tablist" aria-label={t("已打开文件")}>
        {tabs.map((path) => <div key={path} draggable onDragStart={(event) => { event.dataTransfer.setData('text/atlas-file-tab', path); event.dataTransfer.effectAllowed = 'move'; }}
          onDragOver={(event) => { if (event.dataTransfer.types.includes('text/atlas-file-tab')) { event.preventDefault(); event.dataTransfer.dropEffect = 'move'; } }}
          onDrop={(event) => { const source = event.dataTransfer.getData('text/atlas-file-tab'); if (source) { event.preventDefault(); reorderTab(source, path); } }}
          className={cn('flex shrink-0 items-center rounded-t-md', selected === path ? 'bg-overlay text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}
          onContextMenu={(event) => openContextMenu(event, path)}>
          <button role="tab" data-file-tab={path} aria-selected={selected === path} title={path} onClick={() => selectFile(path)}
            onKeyDown={(event) => {
              if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
              event.preventDefault();
              const buttons = Array.from(event.currentTarget.closest('[role="tablist"]')?.querySelectorAll<HTMLButtonElement>('[role="tab"]') ?? []);
              const index = buttons.indexOf(event.currentTarget);
              const target = buttons[(index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length];
              target?.focus();
              const path = target?.getAttribute('data-file-tab');
              if (path) selectFile(path);
            }}
            className="max-w-36 truncate px-2 py-1 text-[11.5px]">{basename(path)}</button>
          <button type="button" aria-label={t(`关闭 ${basename(path)}`)} title={t(`关闭 ${basename(path)}`)} onClick={() => closeFileTab(path)}
            className="mr-1 grid size-5 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
        </div>)}
      </div>
      {recentlyClosed.length > 0 && <div className="relative ml-auto shrink-0">
        <button type="button" aria-label={t("恢复最近关闭的文件")} aria-expanded={showClosedTabs} title={t("恢复最近关闭的文件")} onClick={() => setShowClosedTabs((value) => !value)}
          className="grid size-7 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><History size={13} /></button>
        {showClosedTabs && <div role="menu" aria-label={t("最近关闭的文件")} className="absolute right-0 top-full z-40 mt-1 max-h-52 w-60 overflow-auto rounded-lg border border-line bg-overlay p-1 shadow-xl">
          {recentlyClosed.map((path) => <button key={path} role="menuitem" title={path} onClick={() => {
            setRecentlyClosed((current) => current.filter((item) => item !== path)); setShowClosedTabs(false); selectFile(path);
          }} className="block w-full truncate rounded-md px-2 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{path}</button>)}
        </div>}
      </div>}
    </div>}
    {previewOnly && !file && <Empty title={t("选择要预览的文件")} body={t("从文件标签选择“独立预览”，文件会在这里打开；支持 Markdown、图片、PDF 和 Office 文档。")} />}
    {file && <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl card-surface">
      <div className="flex items-center gap-2 px-3 py-2 text-[12px] text-fg-2 shadow-[inset_0_-1px_0_var(--line)]">
        {previewOnly && <><button type="button" aria-label={t("返回上一个预览文件")} title={t("上一个文件")} disabled={previewHistoryIndex <= 0} onClick={() => movePreviewHistory(-1)} className="rounded px-1.5 py-1 text-fg-3 hover:bg-hover disabled:opacity-40"><ChevronLeft size={14} /></button><button type="button" aria-label={t("前进到下一个预览文件")} title={t("下一个文件")} disabled={previewHistoryIndex >= previewHistory.length - 1} onClick={() => movePreviewHistory(1)} className="rounded px-1.5 py-1 text-fg-3 hover:bg-hover disabled:opacity-40"><ChevronRight size={14} /></button></>}
        <File size={13} className="shrink-0 text-fg-3" /><code className="min-w-0 flex-1 truncate font-mono">{file.path}</code>
        {onCiteToChat !== undefined && mode === 'preview' && <button type="button" title={t("引用当前文件到对话")} aria-label={t("引用当前文件到对话")}
          onClick={() => { onCiteToChat({ kind: 'file', path: file.path }); }}
          className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-1 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">
          <Quote size={12} />{t("引用")}</button>}
        {previewOnly && <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:reveal-file-in-tree', { detail: { path: file.path } }))} className="shrink-0 text-[11.5px] text-brand hover:underline">{t(`在文件树中定位`)}</button>}
        {sandboxEnabled && OFFICE.test(file.path) || (sandboxEnabled && PDF.test(file.path)) ? <button type="button" disabled={sandboxBusy} onClick={() => void runSandboxPreview()} className="shrink-0 text-[11.5px] text-brand hover:underline disabled:opacity-50">{sandboxBusy ? t("Windows Sandbox 渲染中…") : t("虚拟机隔离预览")}</button> : null}
        <FileHistoryMenu workspace={workspace} path={file.path} onView={setVersion} onRestore={(item) => void restoreHistoryVersion(item.id)} onError={setError} />
        {canPreview(file.path) && <div className="flex shrink-0 rounded-md bg-sunken p-0.5" role="group" aria-label={t("显示方式")}>
          {(['preview', 'code'] as const).map((value) => <button key={value} onClick={() => setMode(value)} aria-pressed={mode === value} title={value === 'preview' ? '预览' : '源码'}
            className={cn('grid h-5 w-6 place-items-center rounded', mode === value ? 'bg-overlay text-fg shadow-sm' : 'text-fg-3 hover:text-fg')}>{value === 'preview' ? <Eye size={12} /> : <Code2 size={12} />}</button>)}
        </div>}
        {!previewOnly && canPreview(file.path) && <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:open-file-preview', { detail: { path: file.path } }))} className="shrink-0 text-[11.5px] text-brand hover:underline">{t(`独立预览`)}</button>}
        {mode === 'code' && !version && !file.binary && !file.truncated && (editing
          ? <>
            <button type="button" disabled={!file.sha256 || saving || draft === file.content} onClick={() => void saveDraft()} className="shrink-0 rounded px-2 py-1 text-[11.5px] text-brand hover:bg-hover disabled:opacity-40">{saving ? t("保存中…") : t("保存")}</button>
            <button type="button" onClick={() => { setDraft(file.content); setEditing(false); setSaveConflict(false); }} className="shrink-0 rounded px-2 py-1 text-[11.5px] text-fg-3 hover:bg-hover">{t(`取消`)}</button>
          </>
          : <button type="button" onClick={() => setEditing(true)} className="shrink-0 rounded px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover">{t(`编辑`)}</button>)}
        {mode === 'code' && <div className="flex shrink-0 items-center gap-0.5" role="group" aria-label={t("源码显示设置")}>
          <button type="button" aria-pressed={wrapCode} title={t("切换自动换行")} onClick={() => setWrapCode((value) => !value)} className="rounded px-1.5 py-1 text-[10.5px] text-fg-3 hover:bg-hover">{t(`换行`)}</button>
          <button type="button" aria-label={t("缩小源码字体")} onClick={() => setCodeFontSize((size) => Math.max(9, size - 1))} className="rounded px-1 py-1 text-[11px] text-fg-3 hover:bg-hover">A−</button>
          <button type="button" aria-label={t("放大源码字体")} onClick={() => setCodeFontSize((size) => Math.min(20, size + 1))} className="rounded px-1 py-1 text-[11px] text-fg-3 hover:bg-hover">A+</button>
        </div>}
        {PREVIEWABLE.test(file.path) && <button onClick={() => onPreview(backend.rawFileUrl(workspace, file.path))} className="shrink-0 text-fg-2 hover:text-fg">{t(`在浏览器预览`)}</button>}
        {window.atlasDesktop?.openPath && !workspace.startsWith('ssh://') && <button title={t("用默认程序打开")} aria-label={t("用默认程序打开")} onClick={() => {
          void openExternal(file.path);
        }} className="grid size-6 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><ExternalLink size={13} /></button>}
        <button type="button" title={t("复制相对路径")} aria-label={t("复制相对路径")} onClick={() => void copyPath(file.path)} className="grid size-6 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><Copy size={13} /></button>
        <button type="button" title={t("下载文件")} aria-label={t("下载文件")} onClick={() => downloadFile(file.path)} className="grid size-6 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><Download size={13} /></button>
        <button onClick={() => closeFileTab(file.path)} className="shrink-0 text-fg-3 hover:text-fg">{t(`关闭`)}</button>
      </div>
      {version && <div className="flex items-center gap-2 bg-brand-soft px-3 py-1.5 text-[12px] text-fg">
        <span className="min-w-0 flex-1 truncate">{t(`正在看 ${version.label} 的版本`)}</span>
        <button type="button" aria-pressed={showVersionDiff} onClick={() => setShowVersionDiff((value) => !value)} className="shrink-0 rounded px-2 py-1 hover:bg-hover">{showVersionDiff ? t("只看此版本") : t("查看版本差异")}</button>
        <button onClick={() => void restore()} className="inline-flex shrink-0 items-center gap-1 font-medium hover:underline"><RotateCcw size={12} />{t("恢复这个版本")}</button>
      <button onClick={() => { setVersion(null); setShowVersionDiff(false); }} className="shrink-0 text-fg-2 hover:text-fg">{t(`回到当前`)}</button>
      </div>}
      {saveConflict && <div role="alert" className="flex items-center gap-2 bg-danger-soft px-3 py-2 text-[12px] text-danger">
        <span className="min-w-0 flex-1">{t(`文件已在磁盘上更改。你的编辑仍保留；重新加载会丢弃本地草稿。`)}</span>
        <button type="button" onClick={() => void reloadAfterConflict()} className="shrink-0 underline">{t(`加载磁盘版本`)}</button>
      </div>}
      {showVersionDiff && version && file ? (() => { const diff = diffLines(version.file.content, file.content); return <pre aria-label={t("当前文件与选中历史版本的差异")} className="m-0 min-h-0 flex-1 overflow-auto bg-code p-3 font-mono text-[12px] leading-[1.6]">{diff.truncated && <span className="block text-fg-3">{t('只比较前 600 行；文件后续内容未显示。')}</span>}{diff.lines.map((line, index) => <span key={index} className={`block whitespace-pre-wrap break-all ${line.kind === 'add' ? 'bg-ok-soft text-fg' : line.kind === 'remove' ? 'bg-danger-soft text-fg' : 'text-fg-2'}`}>{line.kind === 'add' ? '+ ' : line.kind === 'remove' ? '− ' : '  '}{line.text || ' '}</span>)}</pre>; })()
        : shown && previewing
        ? <DocumentPreview file={shown} workspace={workspace} onCiteToChat={onCiteToChat}
          onOpenExternal={(path) => { void openExternal(path); }} fallback={MARKDOWN.test(shown.path)
          ? <div className="prose-atlas min-h-0 flex-1 overflow-auto px-4 py-3 text-[13.5px]"><ReactMarkdown remarkPlugins={[remarkGfm]}>{shown.content}</ReactMarkdown></div>
          : OFFICE.test(file.path)
            ? XLSX.test(file.path)
              ? <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                {sheets.length > 1 && <div className="flex shrink-0 gap-1 overflow-x-auto border-b border-line px-2 py-1" role="tablist" aria-label={t("工作表")}>
                  {sheets.map((sheet, index) => <button key={`${index}:${sheet.name}`} role="tab" aria-selected={sheetIndex === index} onClick={() => setSheetIndex(index)}
                    className={cn('shrink-0 rounded-md px-2 py-1 text-[11.5px]', sheetIndex === index ? 'bg-overlay text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}>{sheet.name}</button>)}
                </div>}
                {workbookLoading ? <p role="status" className="m-0 p-4 text-[12.5px] text-fg-3">{t(`正在读取工作簿…`)}</p>
                  : workbookError ? <div role="alert" className="p-4 text-[12.5px] text-danger">{workbookError}</div>
                    : sheets[sheetIndex] && <iframe title={t(`预览工作表 ${sheets[sheetIndex].name}`)} key={`${file.path}:${sheetIndex}`} sandbox=""
                      srcDoc={`<!doctype html><html><head><meta charset="utf-8"><style>body{font:14px system-ui,sans-serif;margin:1rem;color:#20242a}table{border-collapse:collapse;margin:1rem 0;width:100%}td{border:1px solid #bbb;padding:.4rem;white-space:pre-wrap}</style></head><body>${sheets[sheetIndex].html}</body></html>`}
                      className="min-h-0 w-full flex-1 border-0 bg-white" />}
              </div>
              : /\.pptx$/i.test(file.path)
                ? <div className="min-h-0 flex-1 overflow-auto p-3" aria-label={t("PPT 幻灯片与元素")}>
                  {presentationLoading ? <p role="status" className="m-0 p-4 text-[12.5px] text-fg-3">{t(`正在读取演示文稿…`)}</p>
                    : presentationError ? <div role="alert" className="p-4 text-[12.5px] text-danger">{presentationError}</div>
                      : <div className="grid gap-3">{slides.map((slide) => <section key={slide.number} className="rounded-xl border border-line bg-white p-4 text-[#20242a] shadow-sm">
                        <h3 className="m-0 border-b border-[#ddd] pb-2 text-[15px]">{t(`第 ${slide.number} 页 · ${slide.title}`)}</h3>
                        {slide.shapes.map((shape) => <div key={shape.id} className="mt-2 flex items-start gap-2 rounded-lg border border-transparent p-2 hover:border-[#8b7cf6] hover:bg-[#f6f4ff]">
                          <div className="min-w-0 flex-1 whitespace-pre-wrap text-[13px]">{shape.text}</div>
                          <button type="button" className="shrink-0 rounded-md bg-[#eeeaff] px-2 py-1 text-[11px] text-[#4937ac] hover:bg-[#e2dcff]" title={t(`引用第 ${slide.number} 页的 ${shape.name}`)} onClick={() => window.dispatchEvent(new CustomEvent('atlas:add-context-file', { detail: { path: file.path, element: `slide:${slide.number}/shape:${shape.id}`, label: t(`${basename(file.path)} · 第 ${slide.number} 页 · ${shape.name}`) } }))}>{t(`引用元素`)}</button>
                        </div>)}
                      </section>)}</div>}
                </div>
                // Non-interactive office formats are rendered in a sandboxed document.
                : <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                  <p role="status" className="m-0 shrink-0 border-b border-line bg-sunken px-3 py-1.5 text-[11px] text-fg-3">{t(`独立子进程隔离渲染 · 禁用宏 · 临时文件会在结束后清理${sandboxStatus && <> · {sandboxStatus}</>}`)}</p>
                  <iframe title={t(`隔离预览 ${file.path}`)} src={backend.officePreviewUrl(workspace, file.path)} onError={() => setError(t("隔离预览失败；可查看错误提示中的纯文本降级信息，或用外部程序打开。"))} sandbox="" className="min-h-0 w-full flex-1 border-0 bg-white" />
                </div>
          : PDF.test(file.path) && !version
            ? <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
              <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-3 py-1.5">
                <span className="min-w-0 flex-1 text-[11px] text-fg-3">{t(`独立子进程隔离渲染 · 禁用宏 · 临时文件会在结束后清理${sandboxStatus && <> · {sandboxStatus}</>}`)}</span>
                <button type="button" onClick={() => downloadFile(file.path)} className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover"><Download size={12} />{t("下载")}</button>
              </div>
              {pdfError && <div role="alert" className="flex items-center gap-2 px-3 py-2 text-[12px] text-danger">{pdfError}
                <button type="button" onClick={() => void openExternal(file.path)} className="shrink-0 underline">{t(`用外部程序打开`)}</button>
              </div>}
              <iframe key={file.path} title={t(`隔离 PDF 预览 ${file.path}`)} src={backend.officePreviewUrl(workspace, file.path)}
                onError={() => setPdfError('隔离 PDF 渲染失败；服务会尝试纯文本提取作为降级。')}
                onLoad={() => setPdfError('')} sandbox="" className="min-h-0 w-full flex-1 border-0 bg-white" />
            </div>
          : IMAGE.test(file.path)
            ? <button type="button" onClick={() => { setImageZoom(100); setLightbox(true); }} aria-label={t(`放大预览图片 ${file.path}`)}
              className="grid min-h-0 flex-1 place-items-center overflow-auto bg-code p-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
              <img src={backend.rawFileUrl(workspace, file.path)} alt={file.path} onError={() => setError(t("图片预览加载失败。"))} className="max-h-full max-w-full object-contain" />
            </button>
            // The raw endpoint already serves scriptable files sandboxed; the frame gets no same-origin access either way.
            : <iframe title={t(`预览 ${file.path}`)} src={backend.rawFileUrl(workspace, file.path)} onError={() => setError(t("文件预览加载失败。"))} sandbox="allow-scripts" className="min-h-0 w-full flex-1 border-0 bg-white" />} />
        : shown?.binary ? <p className="m-0 p-4 text-[13px] text-fg-3">{version ? t("这个版本是二进制文件，看不了内容；可以恢复后再预览。") : t("这是二进制文件，不能直接预览。")}</p>
        : editing && !version ? <textarea aria-label={t(`编辑 ${file.path}`)} spellCheck={false} value={draft} onChange={(event) => setDraft(event.target.value)}
          wrap={wrapCode ? 'soft' : 'off'} style={{ fontSize: `${codeFontSize}px`, whiteSpace: wrapCode ? 'pre-wrap' : 'pre' }}
          className="m-0 min-h-0 flex-1 resize-none overflow-auto bg-code p-3 font-mono leading-[1.6] text-fg-2 outline-none" />
        : highlightLine && shown?.content ? <pre ref={codeRef} style={{ fontSize: `${codeFontSize}px`, whiteSpace: wrapCode ? 'pre-wrap' : 'pre' }} className="m-0 min-h-0 flex-1 overflow-auto bg-code p-3 font-mono leading-[1.6] text-fg-2">
          {shown.content.split('\n').map((text, index) => {
            const line = index + 1;
            const targetColumn = line === highlightLine && highlightColumn ? Math.max(0, Math.min(text.length, highlightColumn - 1)) : null;
            const rangeHit = highlightRanges.some((range) => line >= range.start && line <= range.end);
            return <span key={line} data-line={line} className={cn((rangeHit || line === highlightLine) && 'bg-brand-soft text-fg shadow-[inset_2px_0_0_var(--brand)]')}>
              {targetColumn === null ? text : <>{text.slice(0, targetColumn)}<span data-column-target className="border-l-2 border-danger bg-danger-soft">{text.slice(targetColumn, targetColumn + 1) || '\u00a0'}</span>{text.slice(targetColumn + 1)}</>}{'\n'}
            </span>;
          })}
          {shown.truncated && t("\n\n…文件太大，只显示了前 512 KB。")}
        </pre>
        : <pre style={{ fontSize: `${codeFontSize}px`, whiteSpace: wrapCode ? 'pre-wrap' : 'pre' }} className="m-0 min-h-0 flex-1 overflow-auto bg-code p-3 font-mono leading-[1.6] text-fg-2">{shown?.content}{shown?.truncated && t("\n\n…文件太大，只显示了前 512 KB。")}</pre>}
    </div>}
    {!previewOnly && contextMenu && <div ref={contextMenuRef} data-file-context-menu role="menu" aria-label={t(`${contextMenu.path} 文件操作`)}
      onContextMenu={(event) => event.preventDefault()} style={{ position: 'fixed', left: contextMenu.x, top: contextMenu.y, zIndex: 80 }}
      className="min-w-52 rounded-lg border border-line bg-overlay p-1 shadow-xl">
      {!contextMenu.directory && <button type="button" role="menuitem" onClick={() => { selectFile(contextMenu.path); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("在 Atlas 中打开")}</button>}
      {!contextMenu.directory && <button type="button" role="menuitem" onClick={() => { addFileToContext(contextMenu.path); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("加入消息上下文")}</button>}
      {!contextMenu.directory && <button type="button" role="menuitem" onClick={() => { void copyFileContent(contextMenu.path); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("复制文件内容")}</button>}
      {!contextMenu.directory && <button type="button" role="menuitem" onClick={() => void openTreeHistory(contextMenu.path)}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("历史版本与差异…")}</button>}
      {!contextMenu.directory && window.atlasDesktop?.openPath && !workspace.startsWith('ssh://') && <button type="button" role="menuitem" onClick={() => { void openExternal(contextMenu.path); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("在外部程序中打开")}</button>}
      {!contextMenu.directory && window.atlasDesktop?.openFileInEditor && editorMenuIds(workspace).map((editor) => <button key={editor} type="button" role="menuitem" onClick={() => { void openInEditor(contextMenu.path, editor); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t(`在 ${EDITOR_LABELS[editor] ?? editor} 中打开`)}</button>)}
      {!contextMenu.directory && workspace.startsWith('ssh://') && window.atlasDesktop?.openFileInEditor && <span className="block px-2.5 py-0.5 text-[10px] text-fg-3">{t("通过 SSH Remote 打开远端文件，需要本机安装对应编辑器")}</span>}
      {window.atlasDesktop?.openPath && !workspace.startsWith('ssh://') && <button type="button" role="menuitem" onClick={() => { void revealInFolder(contextMenu.path, contextMenu.directory); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("在文件管理器中显示")}</button>}
      <button type="button" role="menuitem" onClick={() => { void copyPath(contextMenu.path); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("复制相对路径")}</button>
      {!workspace.startsWith('ssh://') && <button type="button" role="menuitem" onClick={() => { void copyPath(contextMenu.path, true); setContextMenu(null); }}
        className="block w-full rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg">{t("复制绝对路径")}</button>}
    </div>}
    {historyDialogPath && <div role="dialog" aria-modal="true" aria-label={t(`${historyDialogPath} 历史版本`)} className="fixed inset-0 z-[85] grid place-items-center bg-black/35 p-4" onMouseDown={(event) => { if (event.target === event.currentTarget) setHistoryDialogPath(null); }}>
      <section className="flex max-h-[80vh] w-[min(620px,92vw)] flex-col rounded-xl border border-line bg-panel p-4 shadow-xl"><div className="flex items-center gap-2"><h2 className="m-0 min-w-0 flex-1 truncate text-[15px] font-semibold">{t(`历史版本 · ${historyDialogPath}`)}</h2><button aria-label={t("关闭历史版本")} onClick={() => setHistoryDialogPath(null)} className="grid size-7 place-items-center rounded hover:bg-hover"><X size={15} /></button></div>
        {historyVersions === null ? <p role="status" className="m-0 py-6 text-center text-[12px] text-fg-3">{t(`正在读取文件快照与 Git 提交…`)}</p> : !historyVersions.length ? <p className="m-0 py-6 text-center text-[12px] text-fg-3">{t(`还没有可用的历史版本。Atlas 修改文件前会保存快照。`)}</p> : <ul className="m-0 mt-3 grid gap-2 overflow-auto p-0">{historyVersions.map((item) => <li key={item.id} className="flex items-center gap-2 rounded-lg border border-line p-2.5"><span className="min-w-0 flex-1"><b className="block text-[12.5px]">{new Date(item.created_at).toLocaleString('zh-CN')} · {item.source === 'git' ? t("Git 提交") : t("Atlas 快照")}</b><small className="font-mono text-[10.5px] text-fg-3">{item.id} · {item.bytes} B</small></span><button type="button" onClick={() => void viewTreeVersion(historyDialogPath, item)} className="rounded-md border border-line px-2 py-1 text-[11.5px] hover:bg-hover">{t(`查看差异`)}</button><button type="button" onClick={() => void restoreTreeVersion(historyDialogPath, item)} className="rounded-md border border-line px-2 py-1 text-[11.5px] hover:bg-hover">{t(`恢复`)}</button></li>)}</ul>}
      </section>
    </div>}
    {lightbox && file && IMAGE.test(file.path) && <div role="dialog" aria-modal="true" aria-label={t(`图片预览 ${file.path}`)}
      onMouseDown={(event) => { if (event.target === event.currentTarget) setLightbox(false); }}
      className="fixed inset-0 z-[90] flex flex-col bg-black/90 p-3 text-white">
      <div className="flex shrink-0 items-center gap-2">
        <span className="min-w-0 flex-1 truncate text-[12.5px]" title={file.path}>{file.path}</span>
        <button type="button" aria-label={t("缩小图片")} title={t("缩小")} disabled={imageZoom <= 25} onClick={() => setImageZoom((zoom) => Math.max(25, zoom - 25))}
          className="grid size-8 place-items-center rounded-md text-white hover:bg-white/15 disabled:opacity-40"><ZoomOut size={16} /></button>
        <span aria-live="polite" className="min-w-12 text-center text-[12px]">{imageZoom}%</span>
        <button type="button" aria-label={t("放大图片")} title={t("放大")} disabled={imageZoom >= 400} onClick={() => setImageZoom((zoom) => Math.min(400, zoom + 25))}
          className="grid size-8 place-items-center rounded-md text-white hover:bg-white/15 disabled:opacity-40"><ZoomIn size={16} /></button>
        <button type="button" onClick={() => downloadFile(file.path)} className="inline-flex items-center gap-1 rounded-md px-2 py-1.5 text-[12px] text-white hover:bg-white/15"><Download size={14} />{t("下载")}</button>
        <button type="button" aria-label={t("关闭图片预览")} title={t("关闭")} autoFocus onClick={() => setLightbox(false)} className="grid size-8 place-items-center rounded-md text-white hover:bg-white/15"><X size={16} /></button>
      </div>
      <div className="grid min-h-0 flex-1 place-items-center overflow-auto p-4">
        <img src={backend.rawFileUrl(workspace, file.path)} alt={file.path} draggable={false}
          style={{ transform: `scale(${imageZoom / 100})`, transformOrigin: 'center center' }} className="max-h-[82vh] max-w-[90vw] object-contain" />
      </div>
      <p className="m-0 shrink-0 text-center text-[11px] text-white/70">{t(`按 Esc 关闭；可用缩放按钮放大和缩小。`)}</p>
    </div>}
    {sandboxResult && <div role="dialog" aria-modal="true" aria-label={t("Windows Sandbox 隔离预览结果")} className="fixed inset-6 z-[95] flex flex-col overflow-hidden rounded-xl border border-line bg-overlay shadow-2xl">
      <div className="flex shrink-0 items-center gap-3 border-b border-line px-4 py-2"><b className="min-w-0 flex-1 truncate text-[12.5px]">Windows Sandbox · {file?.path}</b><button type="button" onClick={() => setSandboxResult('')} className="rounded px-2 py-1 text-[12px] hover:bg-hover">{t(`关闭`)}</button></div>
      <iframe title={t("Windows Sandbox 渲染结果")} sandbox="" srcDoc={sandboxResult} className="min-h-0 flex-1 border-0 bg-white" />
    </div>}
  </div>;
}
