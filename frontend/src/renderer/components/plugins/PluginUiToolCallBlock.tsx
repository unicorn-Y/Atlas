import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { ChevronRight, PanelRightOpen, Puzzle, RefreshCw } from 'lucide-react';
import PluginUiPage, { type PluginUiDisplayMode } from './PluginUiPage';
import { useAtlasStore } from '../../store/useAtlasStore';

/**
 * Conversation-side renderer for tool results that carry an MCP Apps page.
 *
 * ZCode's `ToolCallBlocks` inspects `_meta.ui.resourceUri` on a tool result and
 * replaces the raw output with `PluginUiToolCallBlock`, which mounts the page
 * in a sandboxed MCP App host inside the conversation. Atlas already had the
 * page host (`PluginUiPage`) and the manifest projection, but no path from a
 * tool result to that host. This module supplies the missing pure decision
 * functions plus the inline card:
 *
 *   tool result / Step
 *     -> parsePluginUiToolResultMeta   (accepts result object, content blocks,
 *                                       JSON strings and ZCode display.ui)
 *     -> matchPluginUiSurface          (resourceUri / surface id / basename)
 *     -> pluginUiToolCallDecision      (render / unavailable / none)
 *     -> PluginUiPage                  (sandboxed iframe + controlled bridge)
 *
 * A `ToolCallBlocks` equivalent does not exist in Atlas; `StepLine` in
 * `components/ConversationActivity.tsx` (or `ToolExecutionCard`) is the single
 * hookup point: when `pluginUiToolCallDecision(...)` returns `render`, mount
 * this component instead of only showing the raw `Detail` row.
 */

/** One row of `GET /api/plugins/ui-surfaces`. */
export type PluginUiSurfaceSummary = {
  plugin: string;
  plugin_title?: string;
  enabled: boolean;
  id: string;
  title: string;
  entry: string;
  resourceUri: string;
  server?: string | string[];
  available: boolean;
  reason: string;
  size?: number | null;
  url: string;
  availability?: string;
  icon?: string;
  source?: string;
};

/** Normalised `_meta.ui` payload of one tool result. */
export type PluginUiToolResultMeta = {
  resourceUri: string;
  pluginId?: string;
  serverName?: string;
  surface?: string;
  preferredDisplayMode?: PluginUiDisplayMode;
  showInline?: boolean;
  isError?: boolean;
};

/** Structural subset of `Step` used by the pure parsing helpers. */
export type PluginUiToolStepLike = {
  result?: string;
  output?: string;
  outputContract?: {
    presentation_meta?: Record<string, unknown>;
    schema?: unknown;
    render?: string;
  };
};

export const PLUGIN_UI_TOOL_RESULT_MAX_META_BYTES = 64 * 1024;
const MAX_TOOL_META_DEPTH = 8;
const MAX_TOOL_META_ITEMS = 32;
const MAX_RESOURCE_URI = 2048;
const MAX_PLUGIN_ID = 200;
const MAX_SURFACE_ID = 128;
const MAX_SERVER_NAME = 128;
const DISPLAY_MODES: readonly PluginUiDisplayMode[] = ['inline', 'side', 'fullscreen'];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function boundedText(value: unknown, limit: number): string {
  if (typeof value !== 'string') return '';
  const text = value.trim();
  if (!text || /[\u0000-\u001f]/.test(text)) return '';
  return text.slice(0, limit);
}

function validResourceUri(value: unknown): string {
  const text = boundedText(value, MAX_RESOURCE_URI);
  if (!text.startsWith('ui://')) return '';
  const rest = text.slice('ui://'.length);
  if (!rest.includes('/')) return '';
  if (rest.split('/').includes('..')) return '';
  return text;
}

function parseUiFields(value: unknown): PluginUiToolResultMeta | null {
  if (!isRecord(value)) return null;
  const resourceUri = validResourceUri(value.resourceUri ?? value.resource_uri);
  if (!resourceUri) return null;
  const meta: PluginUiToolResultMeta = { resourceUri };
  const pluginId = boundedText(value.pluginId ?? value.plugin_id ?? value.plugin, MAX_PLUGIN_ID);
  if (pluginId) meta.pluginId = pluginId;
  const serverName = boundedText(value.serverName ?? value.server_name ?? value.server, MAX_SERVER_NAME);
  if (serverName) meta.serverName = serverName;
  const surface = boundedText(value.surface ?? value.surfaceId ?? value.surface_id, MAX_SURFACE_ID);
  if (surface) meta.surface = surface;
  const mode = boundedText(
    value.preferredDisplayMode ?? value.preferred_display_mode ?? value.displayMode ?? value.display_mode,
    32,
  ).toLowerCase();
  if ((DISPLAY_MODES as readonly string[]).includes(mode)) {
    meta.preferredDisplayMode = mode as PluginUiDisplayMode;
  }
  if (typeof value.showInline === 'boolean') meta.showInline = value.showInline;
  else if (typeof value.show_inline === 'boolean') meta.showInline = value.show_inline;
  if (typeof value.isError === 'boolean') meta.isError = value.isError;
  else if (typeof value.is_error === 'boolean') meta.isError = value.is_error;
  return meta;
}

function uiMetaFromMapping(value: unknown): PluginUiToolResultMeta | null {
  if (!isRecord(value)) return null;
  for (const key of ['ui', 'io.modelcontextprotocol/ui']) {
    const parsed = parseUiFields(value[key]);
    if (parsed) return parsed;
  }
  return parseUiFields(value);
}

/**
 * Extract `_meta.ui.resourceUri` from a tool result of any common shape.
 *
 * Accepted inputs: result objects with `_meta.ui`, lists of MCP content blocks,
 * JSON strings (the timeline stores a clipped JSON rendering), and ZCode-style
 * `display.ui` metadata. Only known result keys are followed, so an unrelated
 * `resourceUri` elsewhere cannot open a page.
 */
export function parsePluginUiToolResultMeta(value: unknown): PluginUiToolResultMeta | null {
  const seen = new Set<object>();
  const walk = (node: unknown, depth: number): PluginUiToolResultMeta | null => {
    if (depth > MAX_TOOL_META_DEPTH) return null;
    if (typeof node === 'string') {
      const text = node.trim();
      if (!text || text.length > PLUGIN_UI_TOOL_RESULT_MAX_META_BYTES) return null;
      if (text[0] !== '{' && text[0] !== '[') return null;
      try {
        return walk(JSON.parse(text) as unknown, depth + 1);
      } catch {
        return null;
      }
    }
    if (isRecord(node)) {
      if (seen.has(node)) return null;
      seen.add(node);
      for (const key of ['_meta', 'meta']) {
        const parsed = uiMetaFromMapping(node[key]);
        if (parsed) return parsed;
      }
      const display = node.display;
      if (isRecord(display)) {
        const parsed = uiMetaFromMapping(display.ui);
        if (parsed) {
          if (!parsed.serverName) {
            const serverName = boundedText(display.serverName ?? display.server_name, MAX_SERVER_NAME);
            if (serverName) parsed.serverName = serverName;
          }
          return parsed;
        }
      }
      for (const key of ['ui', 'io.modelcontextprotocol/ui', 'resourceMeta']) {
        const parsed = uiMetaFromMapping(node[key]);
        if (parsed) return parsed;
      }
      for (const key of [
        'result', 'content', 'contents', 'structuredContent', 'structured_content',
        'data', 'output', 'execution', 'output_contract', 'outputContract',
        'presentation_meta', 'presentationMeta', 'toolCall', 'tool_call', 'raw',
      ]) {
        if (key in node) {
          const parsed = walk(node[key], depth + 1);
          if (parsed) return parsed;
        }
      }
      return null;
    }
    if (Array.isArray(node)) {
      for (const item of node.slice(0, MAX_TOOL_META_ITEMS)) {
        const parsed = walk(item, depth + 1);
        if (parsed) return parsed;
      }
    }
    return null;
  };
  return walk(value, 0);
}

/** Parse the metadata from a timeline Step (output contract first, then result text). */
export function pluginUiToolResultMetaFromStep(step: PluginUiToolStepLike | null | undefined): PluginUiToolResultMeta | null {
  if (!step) return null;
  const fromContract = parsePluginUiToolResultMeta(step.outputContract?.presentation_meta);
  if (fromContract) return fromContract;
  const fromResult = parsePluginUiToolResultMeta(step.result);
  if (fromResult) return fromResult;
  return parsePluginUiToolResultMeta(step.output);
}

/** The plugin part of `ui://plugin/page.html`. */
export function pluginUiResourcePlugin(resourceUri: string): string {
  if (!resourceUri.startsWith('ui://')) return '';
  const rest = resourceUri.slice('ui://'.length);
  return rest.includes('/') ? rest.split('/', 1)[0] : '';
}

function resourceBasename(resourceUri: string): string {
  if (!resourceUri.startsWith('ui://')) return '';
  const path = resourceUri.split('?', 1)[0].split('#', 1)[0];
  const rest = path.slice('ui://'.length);
  if (!rest.includes('/')) return '';
  return rest.split('/').pop() ?? '';
}

function surfaceServers(surface: PluginUiSurfaceSummary): string[] {
  const raw = surface.server;
  const values = Array.isArray(raw) ? raw : [raw];
  return values.filter((value): value is string => typeof value === 'string' && value.length > 0);
}

/**
 * Match tool-result metadata to one surface row.
 *
 * Exact `resourceUri` wins, then an explicit surface id, then a unique page
 * basename. A `pluginId` that contradicts `pluginHint` never matches another
 * plugin's page. `surfaces` may be all rows or one plugin's rows.
 */
export function matchPluginUiSurface(
  surfaces: readonly PluginUiSurfaceSummary[],
  meta: PluginUiToolResultMeta | null | undefined,
  pluginHint = '',
): PluginUiSurfaceSummary | null {
  if (!meta) return null;
  const declaredPlugin = meta.pluginId || pluginHint;
  const uriPlugin = pluginUiResourcePlugin(meta.resourceUri);
  let rows = surfaces.filter((surface) => typeof surface?.resourceUri === 'string');
  if (declaredPlugin) {
    // A caller/declaration-confirmed plugin is authoritative: never fall back
    // to another plugin's page when that plugin has no surfaces here.
    rows = rows.filter((row) => row.plugin === declaredPlugin);
    if (!rows.length) return null;
  } else if (uriPlugin) {
    const scoped = rows.filter((row) => row.plugin === uriPlugin);
    if (scoped.length) rows = scoped;
  }
  const exact = rows.find((row) => row.resourceUri === meta.resourceUri);
  if (exact) return exact;

  if (meta.surface) {
    const byId = rows.find((row) => row.id === meta.surface);
    if (byId) return byId;
  }

  const basename = resourceBasename(meta.resourceUri);
  if (!basename) return null;
  let candidates = rows.filter((row) => resourceBasename(row.resourceUri) === basename);
  if (!candidates.length) {
    candidates = rows.filter((row) => (row.entry || '').replace(/\\/g, '/').split('/').pop() === basename);
  }
  const server = meta.serverName ?? '';
  if (server && candidates.length > 1) {
    const bound = candidates.filter((row) => surfaceServers(row).includes(server));
    if (bound.length) candidates = bound;
  }
  return candidates.length === 1 ? candidates[0] : null;
}

export type PluginUiToolCallDecision =
  | { action: 'none'; reason: 'no-metadata' | 'no-surface' }
  | { action: 'unavailable'; surface: PluginUiSurfaceSummary; reason: string }
  | { action: 'render'; surface: PluginUiSurfaceSummary };

/** Pure rendering decision used by tests and by the future ToolCallBlocks hook. */
export function pluginUiToolCallDecision(
  surfaces: readonly PluginUiSurfaceSummary[],
  meta: PluginUiToolResultMeta | null | undefined,
  pluginHint = '',
): PluginUiToolCallDecision {
  if (!meta) return { action: 'none', reason: 'no-metadata' };
  const surface = matchPluginUiSurface(surfaces, meta, pluginHint);
  if (!surface) return { action: 'none', reason: 'no-surface' };
  if (!surface.available || surface.enabled === false) {
    return { action: 'unavailable', surface, reason: surface.reason || '插件页面不可用' };
  }
  return { action: 'render', surface };
}

const surfaceRequests = new Map<string, Promise<PluginUiSurfaceSummary[]>>();

/** Test seam: drop in-flight/list caches between cases. */
export function resetPluginUiSurfaceCache(): void {
  surfaceRequests.clear();
}

/** Load the surface list once per API base; shared by every inline block. */
export function loadPluginUiSurfaces(apiBaseUrl: string): Promise<PluginUiSurfaceSummary[]> {
  const base = apiBaseUrl.replace(/\/+$/, '');
  const key = `${base}/api/plugins/ui-surfaces`;
  const cached = surfaceRequests.get(key);
  if (cached) return cached;
  const request = (async () => {
    const response = await fetch(key, { headers: { Accept: 'application/json' } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const body = await response.json() as { surfaces?: unknown };
    return Array.isArray(body.surfaces)
      ? body.surfaces.filter((row): row is PluginUiSurfaceSummary => (
        isRecord(row) && typeof row.plugin === 'string' && typeof row.id === 'string'
      ))
      : [];
  })();
  surfaceRequests.set(key, request);
  request.catch(() => surfaceRequests.delete(key));
  return request;
}

export type PluginUiToolCallBlockProps = {
  /** The finished tool step (or any object with result/output/outputContract). */
  step: PluginUiToolStepLike | null | undefined;
  /** Stable id of this tool call; distinguishes multiple page instances. */
  toolCallId?: string;
  apiBaseUrl: string;
  sessionId?: string;
  /** Preloaded list; when omitted the block loads/caches `/api/plugins/ui-surfaces`. */
  surfaces?: readonly PluginUiSurfaceSummary[];
  /** Optional caller-supplied metadata override (avoids re-parsing huge results). */
  meta?: PluginUiToolResultMeta | null;
  /** Initial expanded state. Defaults to true unless `_meta.ui.showInline` is false. */
  defaultExpanded?: boolean;
  /** Optional side-pane bridge: ZCode opens non-inline/fullscreen pages there. */
  onOpenSidePane?: (surface: PluginUiSurfaceSummary, meta: PluginUiToolResultMeta) => void;
  className?: string;
};

/**
 * Inline plugin page for one tool result. Renders nothing when the result has
 * no `_meta.ui.resourceUri` (the normal tool card should stay untouched), a
 * compact notice when the declared page is unavailable, and a sandboxed
 * `PluginUiPage` when it can be served.
 */
export default function PluginUiToolCallBlock({
  step,
  toolCallId,
  apiBaseUrl,
  sessionId,
  surfaces: providedSurfaces,
  meta: providedMeta,
  defaultExpanded,
  onOpenSidePane,
  className,
}: PluginUiToolCallBlockProps) {
  const meta = useMemo(
    () => (providedMeta === undefined ? pluginUiToolResultMetaFromStep(step) : providedMeta),
    [providedMeta, step],
  );
  const [fetchedSurfaces, setFetchedSurfaces] = useState<readonly PluginUiSurfaceSummary[] | null>(null);
  const [listError, setListError] = useState('');
  const [expanded, setExpanded] = useState(defaultExpanded ?? meta?.showInline !== false);
  const [html, setHtml] = useState('');
  const [pageLoading, setPageLoading] = useState(false);
  const [pageError, setPageError] = useState('');
  const loadedSurfaces = providedSurfaces ?? fetchedSurfaces;

  useEffect(() => {
    if (!meta || providedSurfaces) return undefined;
    let cancelled = false;
    loadPluginUiSurfaces(apiBaseUrl)
      .then((rows) => { if (!cancelled) setFetchedSurfaces(rows); })
      .catch((cause: unknown) => {
        if (!cancelled) setListError(cause instanceof Error ? cause.message : String(cause));
      });
    return () => { cancelled = true; };
  }, [apiBaseUrl, providedSurfaces, meta?.resourceUri]);

  useEffect(() => {
    setExpanded(defaultExpanded ?? meta?.showInline !== false);
  }, [defaultExpanded, meta?.showInline, meta?.resourceUri]);

  const decision = useMemo(
    () => (loadedSurfaces ? pluginUiToolCallDecision(loadedSurfaces, meta, meta?.pluginId) : null),
    [loadedSurfaces, meta],
  );
  const surface = decision && 'surface' in decision ? decision.surface : null;
  const instanceId = toolCallId || (surface ? `${surface.plugin}:${surface.id}` : undefined);
  const [serverInstanceId, setServerInstanceId] = useState('');

  // Session-scoped pages get a server-side handle for their lifetime. The
  // handle is idempotent per tool call (two renders of one call share it) and
  // is released when this block unmounts. A backend without the registry route
  // degrades to a purely local instance key, never blocking the page.
  useEffect(() => {
    if (!surface || decision?.action !== 'render' || surface.availability !== 'session'
      || !sessionId || !toolCallId) return undefined;
    const base = apiBaseUrl.replace(/\/+$/, '');
    let cancelled = false;
    let opened = '';
    void fetch(`${base}/api/plugins/${encodeURIComponent(surface.plugin)}/ui/${encodeURIComponent(surface.id)}/instances`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sessionId,
        tool_call_id: toolCallId,
        resource_uri: meta?.resourceUri ?? surface.resourceUri,
      }),
    }).then(async (response) => {
      if (!response.ok) return;
      const body = await response.json() as { instance?: { instance_id?: unknown } };
      const id = body.instance?.instance_id;
      if (!cancelled && typeof id === 'string' && id) {
        opened = id;
        setServerInstanceId(id);
      }
    }).catch(() => undefined);
    return () => {
      cancelled = true;
      if (!opened) return;
      void fetch(
        `${base}/api/plugins/ui-surface-instances/${encodeURIComponent(opened)}?session_id=${encodeURIComponent(sessionId)}`,
        { method: 'DELETE' },
      ).catch(() => undefined);
    };
  }, [apiBaseUrl, decision?.action, meta?.resourceUri, sessionId, surface, toolCallId]);

  const loadPage = useCallback(async () => {
    if (!surface || decision?.action !== 'render') return;
    setPageLoading(true);
    setPageError('');
    try {
      const base = apiBaseUrl.replace(/\/+$/, '');
      const response = await fetch(`${base}${surface.url}`, { headers: { Accept: 'text/html' } });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setHtml(await response.text());
    } catch (cause) {
      setHtml('');
      setPageError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setPageLoading(false);
    }
  }, [apiBaseUrl, decision?.action, surface]);

  useEffect(() => {
    if (!expanded || decision?.action !== 'render') return undefined;
    if (!html && !pageLoading) void loadPage();
    return undefined;
    // `html`/`pageLoading` intentionally omitted: only the first expansion of
    // a surface fetches; the refresh button calls loadPage explicitly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, decision?.action, surface?.url]);

  if (!meta) return null;
  if (listError && !loadedSurfaces) {
    return <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[11.5px] text-danger">
      {t(`读取插件页面失败：${listError}`)}
    </p>;
  }
  if (!decision) return null;
  if (decision.action === 'none') return null;
  if (decision.action === 'unavailable' || !surface) {
    return <section className={className ?? 'rounded-xl bg-sunken px-3 py-2 text-[11.5px] text-fg-3'}
      aria-label={t("插件工具结果页面")}>
      <div className="flex items-center gap-2">
        <Puzzle size={13} className="shrink-0" />
        <span className="min-w-0 flex-1 truncate">{surface?.title ?? meta.resourceUri}</span>
        <span className="shrink-0 text-fg-3">{t(`页面不可用`)}</span>
      </div>
      <p role="status" className="m-0 mt-1 break-words text-[10.5px] text-fg-3">
        {(decision.action === 'unavailable' ? decision.reason : '') || meta.resourceUri}
      </p>
    </section>;
  }

  return <section className={className ?? 'overflow-hidden rounded-xl card-surface text-[13px]'}
    aria-label={t(`${surface.title} 插件工具结果页面`)}
    data-plugin={surface.plugin} data-surface={surface.id} data-instance-id={instanceId}
    data-server-instance-id={serverInstanceId || undefined}>
    <div className="flex min-w-0 items-center gap-2 px-3 py-2.5">
      <Puzzle size={14} className="shrink-0 text-brand" />
      <span className="shrink-0 font-medium text-fg">{surface.title}</span>
      <span className="shrink-0 rounded bg-brand-soft px-1.5 py-0.5 text-[10.5px] text-brand">
        {surface.plugin_title || surface.plugin}
      </span>
      {surface.availability === 'session' ? <span className="shrink-0 text-[10.5px] text-fg-3">{t(`会话页面`)}</span> : null}
      <span className="flex-1" />
      {onOpenSidePane ? <button type="button" onClick={() => onOpenSidePane(surface, meta)}
        className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-fg-3 hover:bg-hover hover:text-fg"
        aria-label={t(`在侧栏打开 ${surface.title}`)}>
        <PanelRightOpen size={12} />{t("侧栏")}
      </button> : null}
      <button type="button" onClick={() => setExpanded((value) => !value)}
        aria-expanded={expanded} aria-label={expanded ? t(`收起插件页面 ${surface.title}`) : t(`展开插件页面 ${surface.title}`)}
        className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">
        <ChevronRight size={12} className={expanded ? 'rotate-90 transition-transform' : 'transition-transform'} />
        {expanded ? t("收起") : t("展开页面")}
      </button>
    </div>
    {expanded ? <div className="px-3 pb-3">
      {pageLoading && !html ? <p className="m-0 py-3 text-[11.5px] text-fg-3">{t(`正在加载插件页面…`)}</p> : null}
      {pageError ? <p role="alert" className="m-0 py-2 text-[11.5px] text-danger">
        {t(`插件页面加载失败：${pageError}`)}
        <button type="button" onClick={() => void loadPage()} className="ml-2 inline-flex items-center gap-1 underline hover:text-fg">
          <RefreshCw size={11} />{t("重试")}
        </button>
      </p> : null}
      {html ? <PluginUiPage
        title={surface.title}
        html={html}
        plugin={surface.plugin}
        surfaceId={surface.id}
        server={surface.server}
        apiBaseUrl={apiBaseUrl}
        sessionId={sessionId}
        instanceId={instanceId}
        onRefresh={() => void loadPage()}
        onClose={() => setExpanded(false)}
        displayModes={meta.preferredDisplayMode === 'side' && !onOpenSidePane
          ? ['inline', 'side']
          : undefined}
      /> : null}
    </div> : null}
  </section>;
}

/**
 * One-line hookup for a tool row: reads the backend URL and the active
 * conversation from the store. `ConversationActivity.StepLine` (and the full
 * `ToolExecutionCard`) can render this below the normal tool summary without
 * threading props. It renders null for results that have no plugin metadata.
 */
export function PluginUiToolCallSlot({
  step, toolCallId, className,
}: {
  step: PluginUiToolStepLike | null | undefined;
  toolCallId?: string;
  className?: string;
}) {
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const sessionId = useAtlasStore((state) => state.activeConversationId || undefined);
  if (!apiBaseUrl) return null;
  return <PluginUiToolCallBlock
    step={step}
    toolCallId={toolCallId}
    apiBaseUrl={apiBaseUrl}
    sessionId={sessionId}
    className={className}
  />;
}
