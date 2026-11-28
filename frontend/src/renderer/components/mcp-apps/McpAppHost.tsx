import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AppBridge,
  MCP_APP_DISPLAY_MODES,
  mcpAppToolEventFromRuntime,
  mcpAppToolEventMatches,
  parseMcpAppDisplayMode,
  type McpAppDisplayMode,
  type McpAppDispatch,
  type McpAppMethod,
  type McpAppNotificationHandler,
  type McpAppPermissions,
  type McpAppToolEvent,
} from './appBridge';
import { mcpAppRetentionPool } from './retentionPool';
import { useAtlasStore } from '../../store/useAtlasStore';

export type McpAppResourceUpdate = { server: string; uri?: string | null; eventId?: string };
export type McpAppHostProps = {
  id: string;
  title: string;
  html: string;
  csp?: { connectDomains?: string[]; resourceDomains?: string[] };
  permissions?: McpAppPermissions;
  onRequest: McpAppDispatch;
  onClose: () => void;
  visible?: boolean;
  /** Structured log notifications the page sent (`notifications/message`). */
  onNotification?: McpAppNotificationHandler;
  /** Resource changes polled by the parent; only subscribed URIs are forwarded. */
  resourceUpdates?: readonly McpAppResourceUpdate[];
  /** Conversation/session this app belongs to; gates streamed tool notifications. */
  sessionId?: string;
  /** Plugin that owns this app page; gates streamed tool notifications. */
  plugin?: string;
  /** MCP server bound to this page; gates streamed tool notifications. */
  server?: string;
  /** Caller-pushed tool lifecycle events (used alongside runtime subscriptions). */
  toolEvents?: readonly McpAppToolEvent[];
  /** Display modes this host accepts. Defaults to inline/side/fullscreen. */
  availableDisplayModes?: readonly McpAppDisplayMode[];
};

/** Methods a user can grant from the inline permission list. */
const GRANTABLE_METHODS: McpAppMethod[] = [
  'tools/call',
  'tools/list',
  'resources/read',
  'resources/subscribe',
  'resources/unsubscribe',
  'sampling/createMessage',
  'elicitation/create',
  'logging/setLevel',
  'ui/update-model-context',
  'ui/message',
  'ui/download-file',
];

const WIDGET_STATE_PREFIX = 'atlas:mcp-app:widget-state:';
const DISPLAY_MODE_SUFFIX = ':display-mode';

export function mcpAppDisplayModeStorageKey(id: string): string {
  return `${WIDGET_STATE_PREFIX}${id}${DISPLAY_MODE_SUFFIX}`;
}

function origin(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname))) return null;
    return url.origin;
  } catch { return null; }
}

function constrainHtml(html: string, csp: McpAppHostProps['csp']): string {
  const connect = [...new Set((csp?.connectDomains ?? []).map(origin).filter((item): item is string => Boolean(item)))];
  const resources = [...new Set((csp?.resourceDomains ?? []).map(origin).filter((item): item is string => Boolean(item)))];
  const policy = `default-src 'none'; script-src 'unsafe-inline' blob: ${resources.join(' ')}; style-src 'unsafe-inline' ${resources.join(' ')}; img-src data: blob: ${resources.join(' ')}; font-src data: ${resources.join(' ')}; connect-src ${connect.join(' ') || "'none'"}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`;
  const meta = `<meta http-equiv="Content-Security-Policy" content="${policy.replaceAll('"', '&quot;')}">`;
  return /<head(?:\s[^>]*)?>/i.test(html) ? html.replace(/<head(?:\s[^>]*)?>/i, (head) => `${head}${meta}`) : `${meta}${html}`;
}

function readWidgetState(id: string): unknown {
  try {
    const raw = window.localStorage.getItem(`${WIDGET_STATE_PREFIX}${id}`);
    return raw === null ? undefined : JSON.parse(raw);
  } catch {
    return undefined;
  }
}

function writeWidgetState(id: string, state: unknown): void {
  try {
    window.localStorage.setItem(`${WIDGET_STATE_PREFIX}${id}`, JSON.stringify(state));
  } catch {
    // Storage may be unavailable (private mode / quota); the in-memory state
    // remains authoritative for this mount.
  }
}

function readDisplayMode(id: string): McpAppDisplayMode {
  try {
    return parseMcpAppDisplayMode(
      window.localStorage.getItem(mcpAppDisplayModeStorageKey(id)),
    ) ?? 'inline';
  } catch {
    return 'inline';
  }
}

function writeDisplayMode(id: string, mode: McpAppDisplayMode): void {
  try {
    window.localStorage.setItem(mcpAppDisplayModeStorageKey(id), mode);
  } catch {
    // Best-effort persistence; the live layout already switched.
  }
}

/** Release the widget-state session cache for one app (called on teardown). */
export function clearMcpAppHostState(id: string): void {
  try {
    window.localStorage.removeItem(`${WIDGET_STATE_PREFIX}${id}`);
    window.localStorage.removeItem(mcpAppDisplayModeStorageKey(id));
  } catch {
    // Nothing else to release when storage is unavailable.
  }
}

function deliverToolEvent(bridge: AppBridge, event: McpAppToolEvent): void {
  if (event.type === 'preparing') {
    bridge.notifyToolInputPartial(event.arguments ?? {}, {
      ...(event.name ? { toolName: event.name } : {}),
      ...(event.chars === undefined ? {} : { chars: event.chars }),
    });
    return;
  }
  bridge.notifyToolCancelled(event.reason ?? 'cancelled');
}

export function McpAppHost({
  id, title, html, csp, permissions = {}, onRequest, onClose, visible = true,
  onNotification, resourceUpdates, sessionId, plugin, server, toolEvents, availableDisplayModes,
}: McpAppHostProps) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(420);
  const [grants, setGrants] = useState<McpAppPermissions>(permissions);
  const [displayMode, setDisplayMode] = useState<McpAppDisplayMode>(() => readDisplayMode(id));
  const displayModeRef = useRef(displayMode);
  const closingRef = useRef(false);
  const seenRuntimeEventsRef = useRef<Set<string>>(new Set());
  // Keep the latest callbacks in refs: inline props from the parent change on
  // every render, and rebuilding the bridge would drop widget state and
  // subscriptions mid-session.
  const requestRef = useRef(onRequest);
  const notificationRef = useRef(onNotification);
  const closePropRef = useRef(onClose);
  const closeFnRef = useRef<(notifyPage?: boolean) => void>(() => undefined);
  const bridgeRef = useRef<AppBridge | null>(null);
  useEffect(() => { requestRef.current = onRequest; }, [onRequest]);
  useEffect(() => { notificationRef.current = onNotification; }, [onNotification]);
  useEffect(() => { closePropRef.current = onClose; }, [onClose]);
  useEffect(() => { displayModeRef.current = displayMode; }, [displayMode]);

  const modes = useMemo<readonly McpAppDisplayMode[]>(
    () => availableDisplayModes?.length ? availableDisplayModes : MCP_APP_DISPLAY_MODES,
    [availableDisplayModes],
  );
  const initialDisplayMode = useMemo(() => readDisplayMode(id), [id]);
  const bridge = useMemo(() => new AppBridge(
    () => frameRef.current, (method, params) => requestRef.current(method, params), grants, 10_000,
    (busy) => mcpAppRetentionPool.touch(id, undefined, busy),
    {
      initialWidgetState: readWidgetState(id),
      persistWidgetState: (state) => writeWidgetState(id, state),
      onNotification: (method, params) => notificationRef.current?.(method, params),
      initialDisplayMode,
      availableDisplayModes: modes,
      onDisplayModeChange: (mode) => { displayModeRef.current = mode; setDisplayMode(mode); writeDisplayMode(id, mode); },
      onTeardownRequest: () => {
        mcpAppRetentionPool.unregister(id);
        closingRef.current = true;
        closeFnRef.current(false);
      },
    },
  ), [id, grants, modes, initialDisplayMode]);
  const srcDoc = useMemo(() => constrainHtml(html, csp), [html, csp]);
  const close = useCallback(async (notifyPage = true) => {
    if (closingRef.current) return;
    closingRef.current = true;
    if (notifyPage) {
      try {
        await bridge.requestResourceTeardown('closed', 1000);
      } catch {
        // A page that never initialized cannot answer; teardown proceeds.
      }
    }
    bridge.dispose();
    mcpAppRetentionPool.unregister(id);
    clearMcpAppHostState(id);
    closePropRef.current();
  }, [bridge, id]);
  useEffect(() => {
    bridgeRef.current = bridge;
    closeFnRef.current = (notifyPage = true) => { void close(notifyPage); };
  }, [bridge, close]);

  useEffect(() => {
    const handleMessage = (event: MessageEvent<unknown>) => {
      if (event.source !== frameRef.current?.contentWindow || !event.data || typeof event.data !== 'object') return;
      const data = event.data as { method?: unknown; params?: { height?: unknown } };
      if (data.method === 'ui/notifications/size-changed' && typeof data.params?.height === 'number') {
        setHeight(Math.max(180, Math.min(1200, Math.round(data.params.height))));
        return;
      }
      void bridge.receive(event);
    };
    window.addEventListener('message', handleMessage);
    mcpAppRetentionPool.register({
      id, visible, busy: false, lastActiveAt: Date.now(),
      release: () => { void closeFnRef.current(); },
    });
    return () => {
      window.removeEventListener('message', handleMessage);
      bridge.dispose();
      mcpAppRetentionPool.unregister(id);
    };
  }, [bridge, id]);

  // Ask the page to release resources before the iframe goes away for good.
  useEffect(() => () => {
    const activeBridge = bridgeRef.current;
    if (!activeBridge) return;
    void activeBridge.requestResourceTeardown('unmount', 250).catch(() => undefined);
    activeBridge.dispose();
  }, []);

  useEffect(() => { mcpAppRetentionPool.touch(id, visible); }, [id, visible]);

  useEffect(() => {
    bridge.notifyHostContextChanged({ visible, title, displayMode });
  }, [bridge, title, visible, displayMode]);

  useEffect(() => {
    for (const update of resourceUpdates ?? []) {
      if (!update.uri) continue;
      bridge.notifyResourceUpdated(update.uri, { server: update.server });
    }
  }, [bridge, resourceUpdates]);

  const association = useMemo(
    () => ({ sessionId, plugin, servers: server ? [server] : [] }),
    [sessionId, plugin, server],
  );

  useEffect(() => {
    for (const event of toolEvents ?? []) {
      if (mcpAppToolEventMatches(event, association)) deliverToolEvent(bridge, event);
    }
  }, [bridge, association, toolEvents]);

  useEffect(() => {
    if (!sessionId && !plugin && !server) return undefined;
    const deliver = (state: { runs?: Array<{ conversationId?: string; events?: Array<{ id?: string; type?: string; data?: Record<string, unknown> }> }> }) => {
      for (const run of state.runs ?? []) {
        for (const event of run.events ?? []) {
          const eventId = typeof event.id === 'string' ? event.id : '';
          if (eventId) {
            if (seenRuntimeEventsRef.current.has(eventId)) continue;
            seenRuntimeEventsRef.current.add(eventId);
          }
          const mapped = mcpAppToolEventFromRuntime(
            { type: String(event.type ?? ''), data: event.data }, String(run.conversationId ?? ''),
          );
          if (mapped && mcpAppToolEventMatches(mapped, association)) deliverToolEvent(bridge, mapped);
        }
      }
    };
    deliver(useAtlasStore.getState());
    return useAtlasStore.subscribe(deliver);
  }, [association, bridge, plugin, server, sessionId]);

  const fullscreen = displayMode === 'fullscreen';
  const side = displayMode === 'side';
  return <section
    hidden={!visible && !fullscreen}
    data-display-mode={displayMode}
    className={fullscreen
      ? 'fixed inset-0 z-[100] grid grid-rows-[auto_minmax(0,1fr)] gap-2 bg-canvas p-4 shadow-xl'
      : 'grid gap-2 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]'}
    aria-label={`${title} MCP App`}
  >
    <header className="flex flex-wrap items-center justify-between gap-2"><strong className="truncate text-[12px]">{title}</strong><button type="button" className="rounded px-2 py-1 text-xs" onClick={() => { void close(); }}>{t(`关闭 App`)}</button></header>
    <fieldset className="flex flex-wrap gap-x-3 gap-y-1 border-0 p-0 text-[10px] text-fg-3"><legend className="mb-1">{t(`允许此 App 请求：`)}</legend>{GRANTABLE_METHODS.map((method) => <label key={method} className="inline-flex items-center gap-1"><input type="checkbox" checked={Boolean(grants[method])} onChange={(event) => setGrants((value) => ({ ...value, [method]: event.target.checked }))} />{method}</label>)}</fieldset>
    <iframe ref={frameRef} title={title} srcDoc={srcDoc} sandbox="allow-scripts" referrerPolicy="no-referrer" style={{ height: fullscreen ? '100%' : side ? Math.max(height, 640) : height }} className="min-h-[180px] w-full rounded-lg border-0 bg-white" />
    <p className="m-0 text-[10px] text-fg-3">{t(`该页面在隔离沙箱中运行；宿主请求受权限、32 KiB 消息上限与超时约束。采样/表单/日志/订阅均经宿主端点代理。`)}</p>
  </section>;
}

export default McpAppHost;
