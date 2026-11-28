/**
 * JSON-RPC bridge for one sandboxed MCP App iframe.
 *
 * The host accepts a message only when it comes from the mounted iframe, has
 * the opaque sandbox origin (`"null"`), declares JSON-RPC 2.0 and stays within
 * `MCP_APP_MAX_MESSAGE_BYTES`. Requests additionally need an explicit grant;
 * `ui/initialize` and notifications are handled before the grant check.
 *
 * Beyond the original tool/resource calls the bridge implements the advanced
 * MCP Apps surface: sampling, elicitation, logging, resource subscriptions,
 * widget-state persistence, host-to-app lifecycle notifications and
 * host-invoked page tools (`tools/list` / `tools/call` in the other
 * direction). The app may answer a host request by posting a JSON-RPC
 * response with the host-issued `host:` id.
 */

export const MCP_APP_MAX_MESSAGE_BYTES = 32 * 1024;
export const MCP_APP_WIDGET_STATE_MAX_BYTES = 64 * 1024;
export const MCP_APP_SANDBOX_ORIGIN = 'null';
export const MCP_APP_PROTOCOL_VERSION = '2025-11-25';

/** Display modes Atlas can apply for an MCP App panel. */
export const MCP_APP_DISPLAY_MODES = ['inline', 'side', 'fullscreen'] as const;
export type McpAppDisplayMode = (typeof MCP_APP_DISPLAY_MODES)[number];

export function parseMcpAppDisplayMode(value: unknown): McpAppDisplayMode | null {
  return typeof value === 'string' && (MCP_APP_DISPLAY_MODES as readonly string[]).includes(value)
    ? value as McpAppDisplayMode
    : null;
}

export type McpAppMethod =
  | 'ui/initialize'
  | 'ui/request-display-mode'
  | 'ui/resource-teardown'
  | 'tools/list'
  | 'tools/call'
  | 'resources/list'
  | 'resources/read'
  | 'resources/subscribe'
  | 'resources/unsubscribe'
  | 'sampling/createMessage'
  | 'elicitation/create'
  | 'logging/setLevel'
  | 'ui/update-model-context'
  | 'ui/message'
  | 'ui/open-link'
  | 'ui/download-file'
  | 'ui/set-widget-state'
  | 'ui/get-widget-state';

export type McpAppNotificationMethod =
  | 'notifications/message'
  | 'notifications/initialized'
  | 'ui/notifications/initialized'
  | 'ui/notifications/size-changed';

export type McpAppPermissions = Partial<Record<McpAppMethod, boolean>>;

export type McpAppRequest = {
  jsonrpc: '2.0';
  id: string | number;
  method: McpAppMethod;
  params?: Record<string, unknown>;
};

export type McpAppReply = { result?: unknown; error?: { code: number; message: string } };
export type McpAppDispatch = (method: McpAppMethod, params: Record<string, unknown>) => Promise<unknown>;
export type McpAppNotificationHandler = (
  method: McpAppNotificationMethod,
  params: Record<string, unknown>,
) => void;

/** One streamed tool-lifecycle signal the host forwards to an associated app page. */
export type McpAppToolEvent = {
  type: 'preparing' | 'cancelled';
  /** Conversation/session id; when present it must match the page's session. */
  sessionId?: string;
  /** Owning plugin; when present it must match the page's plugin. */
  plugin?: string;
  /** MCP server name; when present it must match one of the page's bound servers. */
  server?: string;
  name?: string;
  toolCallId?: string;
  arguments?: Record<string, unknown>;
  preview?: string;
  chars?: number;
  reason?: string;
};

export type McpAppAssociation = {
  sessionId?: string;
  plugin?: string;
  servers?: readonly string[];
};

/**
 * True only when a lifecycle event provably belongs to this page. A page with
 * no association metadata never receives another session's streamed tool data.
 */
export function mcpAppToolEventMatches(
  event: McpAppToolEvent, association: McpAppAssociation,
): boolean {
  const servers = association.servers ?? [];
  if (event.sessionId && association.sessionId) {
    if (event.sessionId !== association.sessionId) return false;
    return true;
  }
  if (event.plugin && association.plugin) {
    if (event.plugin !== association.plugin) return false;
    return true;
  }
  if (event.server) return servers.includes(event.server);
  if (event.name) {
    return servers.some((server) => event.name === server || event.name!.startsWith(`${server}__`));
  }
  // A bare event (e.g. run.cancelled) is only safe for a page that declared a
  // session or plugin; broadcasting it would cross-talk between widgets.
  return false;
}

/**
 * Best-effort recovery of streamed JSON arguments. The runtime's
 * ``tool.preparing.preview`` is the tail of the raw JSON, so a plain parse
 * fails while arguments are incomplete; closing open strings/braces makes the
 * already received fields usable to the page.
 */
export function recoverMcpAppPartialArguments(value: unknown): Record<string, unknown> {
  if (isRecord(value)) return value;
  if (typeof value !== 'string') return {};
  const text = value.trim();
  if (!text) return {};
  const parse = (candidate: string): Record<string, unknown> | null => {
    try {
      const parsed: unknown = JSON.parse(candidate);
      return isRecord(parsed) ? parsed : null;
    } catch {
      return null;
    }
  };
  const direct = parse(text);
  if (direct) return direct;
  const wrapped = text.startsWith('{') || text.startsWith('[') ? text : `{${text}}`;
  let inString = false;
  let escaped = false;
  const stack: string[] = [];
  for (const char of wrapped) {
    if (inString) {
      if (escaped) escaped = false;
      else if (char === '\\') escaped = true;
      else if (char === '"') inString = false;
      continue;
    }
    if (char === '"') inString = true;
    else if (char === '{') stack.push('}');
    else if (char === '[') stack.push(']');
    else if (char === '}' || char === ']') stack.pop();
  }
  let candidate = wrapped;
  if (inString) candidate += '"';
  candidate = candidate.replace(/,\s*$/, '').replace(/:\s*$/, ':null');
  while (stack.length) candidate += stack.pop();
  const recovered = parse(candidate);
  if (recovered) return recovered;
  return { preview: text.slice(-2000) };
}

/** The reason when an error means cancellation, else null (ordinary failures are not cancels). */
export function mcpAppCancellationReason(error: unknown): string | null {
  if (error && typeof error === 'object') {
    const record = error as Record<string, unknown>;
    if (record.cancelled === true) {
      return typeof record.reason === 'string' && record.reason ? record.reason.slice(0, 200) : 'cancelled';
    }
    if (record.name === 'AbortError') {
      return typeof record.message === 'string' && record.message ? record.message.slice(0, 200) : 'aborted';
    }
    if (typeof record.code === 'string' && /^(cancel(?:led|ed)?|abort(?:ed)?|stopped)$/i.test(record.code)) {
      return record.code;
    }
  }
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : '';
  return /(?:^|\b)(cancelled|canceled|aborted|stopped)(?:\b|$)|已取消|已停止/i.test(message)
    ? message.slice(0, 200)
    : null;
}

/** True when a tool terminal payload explicitly reports cancellation. */
export function isMcpAppToolCancelledResult(result: unknown): boolean {
  if (!isRecord(result)) return false;
  const category = result.error_category ?? result.errorCategory;
  if (result.isError === true && typeof category === 'string'
    && /^(cancel(?:led|ed)?|cancelled)$/i.test(category)) return true;
  return result.cancelled === true
    || result.status === 'cancelled' || result.status === 'canceled'
    || category === 'cancelled';
}

/**
 * Convert one runtime event (`tool.preparing` / `run.cancelled` / cancelled
 * `tool.completed`) into the host-side lifecycle shape forwarded to a page.
 * Ordinary tool failures return null and are never reported as cancellations.
 */
export function mcpAppToolEventFromRuntime(
  event: { type: string; data?: Record<string, unknown> },
  sessionId = '',
): McpAppToolEvent | null {
  const data = isRecord(event.data) ? event.data : {};
  const plugin = typeof data.plugin === 'string' ? data.plugin : undefined;
  const server = typeof data.server === 'string' ? data.server
    : typeof data.server_name === 'string' ? data.server_name : undefined;
  const name = typeof data.name === 'string' ? data.name.slice(0, 256) : undefined;
  if (event.type === 'tool.preparing') {
    const preview = typeof data.preview === 'string' ? data.preview : '';
    const chars = typeof data.chars === 'number' && Number.isFinite(data.chars)
      ? Math.max(0, Math.floor(data.chars)) : undefined;
    const rawArguments = isRecord(data.arguments) ? data.arguments : undefined;
    return {
      type: 'preparing',
      ...(sessionId ? { sessionId } : {}),
      ...(plugin ? { plugin } : {}),
      ...(server ? { server } : {}),
      ...(name ? { name } : {}),
      ...(typeof data.tool_call_id === 'string' ? { toolCallId: data.tool_call_id } : {}),
      arguments: rawArguments ?? recoverMcpAppPartialArguments(preview),
      ...(preview ? { preview } : {}),
      ...(chars === undefined ? {} : { chars }),
    };
  }
  if (event.type === 'run.cancelled') {
    const reason = typeof data.reason === 'string' && data.reason ? data.reason : 'run cancelled';
    return { type: 'cancelled', ...(sessionId ? { sessionId } : {}), ...(plugin ? { plugin } : {}), reason };
  }
  if (event.type === 'tool.completed' && data.is_error === true) {
    const category = data.error_category ?? data.errorCategory;
    if (typeof category !== 'string' || !/^cancel(?:led|ed)?$/i.test(category)) return null;
    return {
      type: 'cancelled',
      ...(sessionId ? { sessionId } : {}),
      ...(plugin ? { plugin } : {}),
      ...(server ? { server } : {}),
      ...(name ? { name } : {}),
      reason: 'tool cancelled',
    };
  }
  return null;
}

export type AppBridgeOptions = {
  /** Expected sandbox origin; sandboxed `srcdoc` documents report `"null"`. */
  origin?: string;
  /** Upper bound for one page message, in UTF-8 bytes of JSON. */
  maxMessageBytes?: number;
  /** State restored from the host store before the page initializes. */
  initialWidgetState?: unknown;
  /** Persist a state the page set through `ui/set-widget-state`. */
  persistWidgetState?: (state: unknown) => void;
  /** Observe notifications the page sent. */
  onNotification?: McpAppNotificationHandler;
  /** Display mode restored before the page initializes. */
  initialDisplayMode?: McpAppDisplayMode;
  /** Display modes the host accepts for this app. */
  availableDisplayModes?: readonly McpAppDisplayMode[];
  /** Persist or apply an accepted display mode. */
  onDisplayModeChange?: (mode: McpAppDisplayMode) => void;
  /** The page asked to release its resources (`ui/resource-teardown`). */
  onTeardownRequest?: (reason: string) => void;
};

/** Methods the page may request (after a grant). Notifications are separate. */
const REQUEST_METHODS = new Set<McpAppMethod>([
  'ui/initialize', 'ui/request-display-mode', 'ui/resource-teardown', 'tools/list', 'tools/call',
  'resources/list', 'resources/read', 'resources/subscribe', 'resources/unsubscribe',
  'sampling/createMessage', 'elicitation/create', 'logging/setLevel',
  'ui/update-model-context', 'ui/message', 'ui/open-link', 'ui/download-file',
  'ui/set-widget-state', 'ui/get-widget-state',
]);

const NOTIFICATION_METHODS = new Set<McpAppNotificationMethod>([
  'notifications/message', 'notifications/initialized',
  'ui/notifications/initialized', 'ui/notifications/size-changed',
]);

/** Methods served entirely by the bridge (no host dispatch). */
const LOCAL_METHODS = new Set<McpAppMethod>([
  'ui/initialize', 'ui/set-widget-state', 'ui/get-widget-state', 'ui/resource-teardown',
]);

export const MCP_APP_HOST_CAPABILITIES = {
  // Official MCP Apps shape: the SDK's zod schema strips unknown keys, so the
  // capability names must match exactly (serverTools / serverResources), and
  // every ZCode extension lives under `experimental["zcode/…"]`.
  openLinks: {},
  serverTools: {},
  serverResources: { listChanged: true },
  logging: {},
  sampling: {},
  downloadFile: {},
  message: { text: {} },
  updateModelContext: { text: {} },
  experimental: {
    'zcode/widgetState': {},
    'zcode/resourceSubscribe': {},
  },
} as const;

/** Build the standard hostContext every MCP Apps page expects at initialize. */
export function mcpAppHostContext(
  displayMode: string,
  availableDisplayModes: readonly string[],
  widgetState?: unknown,
): Record<string, unknown> {
  let theme: 'light' | 'dark' = 'light';
  let locale = 'en-US';
  let width = 0;
  try {
    theme = document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
    locale = navigator.language || locale;
    width = Math.max(0, Math.round(window.innerWidth || 0));
  } catch {
    // Non-browser unit tests keep the documented defaults.
  }
  let timeZone = 'UTC';
  try {
    timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    // Intl unavailable: keep UTC.
  }
  return {
    theme,
    locale,
    displayMode,
    availableDisplayModes: [...availableDisplayModes],
    containerDimensions: { width, maxHeight: 1200 },
    safeAreaInsets: { top: 0, right: 0, bottom: 0, left: 0 },
    platform: typeof window !== 'undefined' && window.atlasDesktop ? 'desktop' : 'web',
    userAgent: 'atlas',
    timeZone,
    deviceCapabilities: { hover: true, touch: false },
    ...(widgetState === undefined ? {} : { 'zcode/widgetState': widgetState }),
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function requestId(value: unknown): string | number | undefined {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined;
  if (typeof value === 'string' && value.length > 0 && value.length <= 128) return value;
  return undefined;
}

function utf8Bytes(value: string): number {
  try {
    return new TextEncoder().encode(value).length;
  } catch {
    return value.length * 2;
  }
}

/** True when a serialized page message stays within the configured budget. */
export function withinMcpAppMessageLimit(data: unknown, limit = MCP_APP_MAX_MESSAGE_BYTES): boolean {
  try {
    return utf8Bytes(JSON.stringify(data)) <= limit;
  } catch {
    return false;
  }
}

/** Handles only JSON-RPC messages from the mounted app iframe and applies explicit grants. */
export class AppBridge {
  private readonly pending = new Map<string | number, number>();
  private readonly pendingHost = new Map<string | number, {
    resolve: (value: unknown) => void;
    reject: (reason: Error) => void;
    timer: number;
  }>();
  private readonly subscriptions = new Set<string>();
  private readonly origin: string;
  private readonly maxMessageBytes: number;
  private readonly persistWidgetState?: (state: unknown) => void;
  private readonly onNotification?: McpAppNotificationHandler;
  private readonly availableDisplayModes: readonly McpAppDisplayMode[];
  private readonly onDisplayModeChange?: (mode: McpAppDisplayMode) => void;
  private readonly onTeardownRequest?: (reason: string) => void;
  private widgetState: unknown;
  private displayMode: McpAppDisplayMode;
  private hostSequence = 0;
  private disposed = false;

  constructor(
    private readonly frame: () => HTMLIFrameElement | null,
    private readonly dispatch: McpAppDispatch,
    private readonly permissions: McpAppPermissions,
    private readonly timeoutMs = 10_000,
    private readonly onBusyChange?: (busy: boolean) => void,
    options: AppBridgeOptions = {},
  ) {
    this.origin = options.origin ?? MCP_APP_SANDBOX_ORIGIN;
    this.maxMessageBytes = options.maxMessageBytes ?? MCP_APP_MAX_MESSAGE_BYTES;
    this.persistWidgetState = options.persistWidgetState;
    this.onNotification = options.onNotification;
    this.onDisplayModeChange = options.onDisplayModeChange;
    this.onTeardownRequest = options.onTeardownRequest;
    this.availableDisplayModes = options.availableDisplayModes?.length
      ? options.availableDisplayModes
      : MCP_APP_DISPLAY_MODES;
    const initial = parseMcpAppDisplayMode(options.initialDisplayMode);
    this.displayMode = initial && this.availableDisplayModes.includes(initial) ? initial : 'inline';
    this.widgetState = options.initialWidgetState;
  }

  async receive(event: MessageEvent<unknown>): Promise<boolean> {
    const frame = this.frame();
    if (this.disposed || !frame?.contentWindow || event.source !== frame.contentWindow) return false;
    // The sandboxed document's origin is opaque; anything else is a foreign
    // window that happens to share the source object in a synthetic test.
    if (event.origin !== this.origin) return false;
    const data = event.data;
    if (!isRecord(data) || data.jsonrpc !== '2.0') return false;
    const id = requestId(data.id);
    if (!withinMcpAppMessageLimit(data, this.maxMessageBytes)) {
      if (id !== undefined && typeof data.method === 'string') {
        this.reply(id, { error: { code: -32600, message: 'Message exceeds the 32 KiB limit.' } });
      }
      return true;
    }

    // A response to a host-initiated request (page tools). It has no method.
    if (typeof data.method !== 'string' && ('result' in data || 'error' in data) && id !== undefined
      && this.pendingHost.has(id)) {
      this.settleHostRequest(id, data);
      return true;
    }

    if (typeof data.method !== 'string' || data.method.length > 128) return false;
    const method = data.method.trim();

    if (NOTIFICATION_METHODS.has(method as McpAppNotificationMethod)) {
      // Notifications never carry an id or a reply.
      if (id === undefined) {
        this.handleNotification(method as McpAppNotificationMethod, isRecord(data.params) ? data.params : {});
      }
      return true;
    }
    if (!REQUEST_METHODS.has(method as McpAppMethod)) {
      if (id !== undefined) {
        this.reply(id, { error: { code: -32601, message: `Unknown method: ${method}` } });
      }
      return true;
    }
    const appMethod = method as McpAppMethod;
    if (id === undefined) return false;
    if (appMethod === 'ui/initialize') {
      const requestedVersion = isRecord(data.params) && typeof data.params.protocolVersion === 'string'
        ? data.params.protocolVersion : MCP_APP_PROTOCOL_VERSION;
      this.reply(id, { result: {
        protocolVersion: requestedVersion,
        hostInfo: { name: 'Atlas', version: '1' },
        hostCapabilities: MCP_APP_HOST_CAPABILITIES,
        hostContext: {
          ...mcpAppHostContext(this.displayMode, this.availableDisplayModes, this.widgetState),
        },
        ...(this.widgetState === undefined ? {} : { widgetState: this.widgetState }),
      } });
      return true;
    }
    if (LOCAL_METHODS.has(appMethod)) {
      try {
        this.reply(id, { result: this.handleLocal(appMethod, isRecord(data.params) ? data.params : {}) });
      } catch (error) {
        this.reply(id, {
          error: { code: -32602, message: error instanceof Error ? error.message.slice(0, 300) : 'Invalid params.' },
        });
      }
      return true;
    }
    if (appMethod === 'ui/request-display-mode') {
      this.applyDisplayMode(id, isRecord(data.params) ? data.params : {});
      return true;
    }
    if (!this.permissions[appMethod]) {
      this.reply(id, { error: { code: -32001, message: `Permission denied: ${appMethod}` } });
      return true;
    }
    if (this.pending.has(id)) {
      this.reply(id, { error: { code: -32600, message: 'Duplicate request id.' } });
      return true;
    }
    const timer = window.setTimeout(() => {
      this.pending.delete(id);
      this.reply(id, { error: { code: -32000, message: 'Host request timed out.' } });
      if (!this.pending.size) this.onBusyChange?.(false);
    }, this.timeoutMs);
    this.pending.set(id, timer);
    this.onBusyChange?.(true);
    try {
      const params = isRecord(data.params) ? data.params : {};
      // Standard lifecycle notifications around a tool call are emitted even
      // when the host dispatch rejects; the page can still render the result.
      if (appMethod === 'tools/call') {
        this.notifyToolInput(params.name, isRecord(params.arguments) ? params.arguments : {});
      }
      if (appMethod === 'resources/subscribe' && typeof params.uri === 'string') {
        this.subscriptions.add(params.uri);
      }
      if (appMethod === 'resources/unsubscribe' && typeof params.uri === 'string') {
        this.subscriptions.delete(params.uri);
      }
      const result = await this.dispatch(appMethod, params);
      if (!this.disposed && this.pending.has(id)) {
        if (appMethod === 'tools/call') {
          if (isMcpAppToolCancelledResult(result)) {
            this.notifyToolCancelled(typeof (result as Record<string, unknown>).reason === 'string'
              ? String((result as Record<string, unknown>).reason) : 'cancelled');
          } else {
            this.notifyToolResult(result);
          }
        }
        this.reply(id, { result });
      }
    } catch (error) {
      if (!this.disposed && this.pending.has(id)) {
        const message = error instanceof Error ? error.message.slice(0, 300) : 'Host request failed.';
        if (appMethod === 'tools/call') {
          const reason = mcpAppCancellationReason(error);
          if (reason !== null) this.notifyToolCancelled(reason);
          else this.notifyToolResult({ content: [{ type: 'text', text: message }], isError: true });
        }
        this.reply(id, { error: { code: -32000, message } });
      }
    } finally {
      const pendingTimer = this.pending.get(id);
      if (pendingTimer != null) window.clearTimeout(pendingTimer);
      this.pending.delete(id);
      if (!this.pending.size) this.onBusyChange?.(false);
    }
    return true;
  }

  notify(method: string, params: Record<string, unknown>): void {
    if (this.disposed) return;
    this.frame()?.contentWindow?.postMessage({ jsonrpc: '2.0', method, params }, '*');
  }

  /** Host-to-app: the arguments of the tool call that produced this view. */
  notifyToolInput(name: unknown, args: Record<string, unknown>): void {
    const toolName = typeof name === 'string' ? name.slice(0, 256) : '';
    this.notify('ui/notifications/tool-input', {
      ...(toolName ? { toolInfo: { tool: { name: toolName } } } : {}),
      arguments: args,
    });
  }

  /** Host-to-app: the standard MCP `CallToolResult`. */
  notifyToolResult(result: unknown): void {
    this.notify('ui/notifications/tool-result', isRecord(result) ? result : { content: [] });
  }

  /** Host-to-app: streamed, best-effort tool arguments before the complete input. */
  notifyToolInputPartial(args: Record<string, unknown>, extra: { toolName?: string; chars?: number } = {}): void {
    const toolName = typeof extra.toolName === 'string' ? extra.toolName.slice(0, 256) : '';
    const chars = typeof extra.chars === 'number' && Number.isFinite(extra.chars)
      ? Math.max(0, Math.floor(extra.chars)) : undefined;
    this.notify('ui/notifications/tool-input-partial', {
      ...(toolName ? { toolInfo: { tool: { name: toolName } } } : {}),
      arguments: isRecord(args) ? args : {},
      ...(chars === undefined ? {} : { chars }),
    });
  }

  /** Host-to-app: theme/context changes, including the persisted widget state. */
  notifyHostContextChanged(context: Record<string, unknown>): void {
    this.notify('ui/notifications/host-context-changed', {
      ...(context ?? {}),
      ...(typeof context?.displayMode === 'string' ? {} : { displayMode: this.displayMode }),
      ...(this.widgetState === undefined ? {} : { widgetState: this.widgetState }),
    });
  }

  /** Host-to-app: one subscribed resource changed on the server. */
  notifyResourceUpdated(uri: string, extra: Record<string, unknown> = {}): void {
    if (!this.subscriptions.has(uri)) return;
    this.notify('notifications/resources/updated', { uri, ...extra });
  }

  /** Host-to-app: a tool call was cancelled before it produced a result. */
  notifyToolCancelled(reason = 'cancelled'): void {
    this.notify('ui/notifications/tool-cancelled', { reason: reason.slice(0, 200) });
  }

  /** Current display mode, including a mode restored from host state. */
  getDisplayMode(): McpAppDisplayMode {
    return this.displayMode;
  }

  /** Apply a display mode from the host UI (e.g. a toolbar) without a page request. */
  setDisplayMode(mode: McpAppDisplayMode): void {
    const parsed = parseMcpAppDisplayMode(mode);
    if (!parsed || !this.availableDisplayModes.includes(parsed) || parsed === this.displayMode) return;
    this.displayMode = parsed;
    this.onDisplayModeChange?.(parsed);
    this.notifyHostContextChanged({ displayMode: parsed });
  }

  /** URIs the page currently subscribed to; teardown uses this to unsubscribe. */
  getSubscriptions(): string[] {
    return [...this.subscriptions];
  }

  /**
   * Host-to-app: ask the page to release resources before the iframe is
   * removed. Waits for the page's JSON-RPC response, then clears host-side
   * subscriptions and the in-memory widget-state cache.
   */
  async requestResourceTeardown(reason = 'closed', timeoutMs = 1000): Promise<void> {
    if (this.disposed) return;
    try {
      await this.requestHostMethod('ui/resource-teardown', { reason: reason.slice(0, 200) }, timeoutMs);
    } finally {
      this.releaseSessionState();
    }
  }

  /** Drop subscriptions and the widget-state session cache without disposing. */
  releaseSessionState(): void {
    this.subscriptions.clear();
    this.widgetState = undefined;
  }

  /** Replace the in-memory widget state (used when restoring a session). */
  setWidgetState(state: unknown): void {
    this.widgetState = state;
  }

  /** Ask the page for the tools it registered (`onlisttools`). */
  requestPageTools(): Promise<unknown> {
    return this.requestHostMethod('tools/list', {});
  }

  /** Invoke one page-registered tool (`oncalltool`). */
  callPageTool(name: string, args: Record<string, unknown> = {}): Promise<unknown> {
    if (!name || name.length > 256) return Promise.reject(new Error('Page tool name is required.'));
    return this.requestHostMethod('tools/call', { name, arguments: args });
  }

  dispose(): void {
    this.disposed = true;
    const wasBusy = this.pending.size > 0 || this.pendingHost.size > 0;
    for (const timer of this.pending.values()) window.clearTimeout(timer);
    for (const pending of this.pendingHost.values()) {
      window.clearTimeout(pending.timer);
      pending.reject(new Error('MCP App host disposed.'));
    }
    this.pending.clear();
    this.pendingHost.clear();
    this.releaseSessionState();
    if (wasBusy) this.onBusyChange?.(false);
  }

  private requestHostMethod(
    method: 'tools/list' | 'tools/call' | 'ui/resource-teardown',
    params: Record<string, unknown>,
    timeoutMs = this.timeoutMs,
  ): Promise<unknown> {
    if (this.disposed) return Promise.reject(new Error('MCP App host disposed.'));
    this.hostSequence += 1;
    const id = `host:${this.hostSequence}`;
    return new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => {
        this.pendingHost.delete(id);
        reject(new Error(`MCP App page did not answer ${method} in time.`));
      }, timeoutMs);
      this.pendingHost.set(id, { resolve, reject, timer });
      // The opaque sandbox has no usable origin string; the source check in
      // `receive` still bounds who may answer.
      this.frame()?.contentWindow?.postMessage({ jsonrpc: '2.0', id, method, params }, '*');
    });
  }

  private applyDisplayMode(id: string | number, params: Record<string, unknown>): void {
    const requested = parseMcpAppDisplayMode(params.mode);
    if (!requested || !this.availableDisplayModes.includes(requested)) {
      // Decline by returning the mode that is actually applied.
      this.reply(id, { result: { mode: this.displayMode } });
      return;
    }
    if (requested !== this.displayMode) {
      this.displayMode = requested;
      this.onDisplayModeChange?.(requested);
    }
    this.reply(id, { result: { mode: this.displayMode } });
  }

  private settleHostRequest(id: string | number, data: Record<string, unknown>): void {
    const pending = this.pendingHost.get(id);
    if (!pending) return;
    window.clearTimeout(pending.timer);
    this.pendingHost.delete(id);
    if (data.error !== undefined) {
      const error = isRecord(data.error) ? data.error : {};
      const message = typeof error.message === 'string' ? error.message : 'Page request failed.';
      pending.reject(new Error(message.slice(0, 300)));
      return;
    }
    pending.resolve(data.result);
  }

  private handleNotification(method: McpAppNotificationMethod, params: Record<string, unknown>): void {
    this.onNotification?.(method, params);
  }

  private handleLocal(method: McpAppMethod, params: Record<string, unknown>): unknown {
    if (method === 'ui/get-widget-state') return { widgetState: this.widgetState ?? {} };
    if (method === 'ui/resource-teardown') {
      const reason = typeof params.reason === 'string' ? params.reason.slice(0, 200) : 'page-requested';
      this.releaseSessionState();
      this.onTeardownRequest?.(reason);
      return {};
    }
    if (method === 'ui/set-widget-state') {
      const state = params.widgetState ?? params.state;
      if (state === undefined) throw new Error('ui/set-widget-state requires widgetState.');
      if (!withinMcpAppMessageLimit(state, MCP_APP_WIDGET_STATE_MAX_BYTES)) {
        throw new Error('Widget state exceeds the 64 KiB limit.');
      }
      let stored: unknown;
      try {
        stored = structuredClone(state);
      } catch {
        stored = state;
      }
      this.widgetState = stored;
      this.persistWidgetState?.(stored);
      return { widgetState: this.widgetState };
    }
    throw new Error(`Unknown local method: ${method}`);
  }

  private reply(id: string | number, reply: McpAppReply): void {
    this.frame()?.contentWindow?.postMessage({ jsonrpc: '2.0', id, ...reply }, '*');
  }
}