import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../../services/api';
import { ApprovalCard } from '../approval/ApprovalCard';
import {
  isMcpAppToolCancelledResult,
  mcpAppCancellationReason,
  mcpAppToolEventFromRuntime,
  mcpAppToolEventMatches,
  parseMcpAppDisplayMode,
  recoverMcpAppPartialArguments,
  mcpAppHostContext,
  type McpAppToolEvent,
} from '../mcp-apps/appBridge';
import { useAtlasStore } from '../../store/useAtlasStore';

/**
 * A manifest `ui.surfaces` page rendered in a sandboxed panel with a controlled
 * postMessage bridge.
 *
 * The document is untrusted plugin HTML. It runs in an opaque-origin iframe
 * (`sandbox="allow-scripts"` without `allow-same-origin`), so it cannot reach
 * the host directly or make network requests (the CSP keeps `connect-src`
 * closed). The page talks to the host through two whitelisted shapes:
 *
 * 1. The Atlas-native `{type: 'atlas:*'}` messages:
 *    - `{type: 'atlas:message', text}`: the page acts as the user and sends a
 *      chat message; the store forwards it to `sendMessage()`.
 *    - `{type: 'atlas:update-context', text}`: the page asks for model context;
 *      the store keeps it in `pendingPluginContext`.
 *    - `{type: 'atlas:call-tool', name, args}`: the page asks the host to call a
 *      tool on the MCP server the plugin itself declares.
 * 2. MCP Apps JSON-RPC 2.0 requests (`{jsonrpc: '2.0', id, method, params}`):
 *    - `ui/initialize` returns `hostInfo`/`hostCapabilities`.
 *    - `tools/list` lists the tools of the surface's bound MCP server.
 *    - `tools/call` calls `/api/mcp/apps/tools/call` for that server.
 *    - `resources/read` reads a resource through `/api/mcp/resources/read`.
 *    - `ui/message` / `ui/update-model-context` mirror the native events.
 *    - `ui/open-link` opens only http(s) URLs through `window.open`.
 *    - `ui/download-file` saves bounded, allow-listed content through a data URL.
 *    - `ui/size-changed` resizes this iframe.
 *    - `sampling/createMessage` proxies one bounded, server-allow-listed model
 *      request through `/api/mcp/apps/sample`; only text/model come back.
 *    - `elicitation/create` registers a pending approval through
 *      `/api/mcp/apps/elicit`, renders an in-panel approval/form card, and only
 *      accepts after `POST /api/approvals/{id}/decide` allows it.
 *    - `logging/setLevel` filters page `notifications/message` records, which
 *      are scrubbed and forwarded to `/api/mcp/apps/log`.
 *    - `resources/subscribe` / `unsubscribe` forward to the connected server;
 *      matching server pushes become `notifications/resources/updated`.
 *    - `ui/set-widget-state` / `ui/get-widget-state` persist bounded JSON in
 *      this host's local storage, keyed by plugin/surface/server.
 *    - `ui/register-tool` (and host-issued `tools/list` / `tools/call`) cover
 *      page-registered tools; they stay hidden until the host approves them.
 *
 * The host only accepts a request when `event.source` is this iframe's
 * `contentWindow`, the origin is the opaque sandbox origin (`"null"`), the
 * message shape is whitelisted and the serialized request is at most
 * `PLUGIN_UI_MAX_MESSAGE_BYTES`. That keeps other windows and oversized
 * payloads out of both bridges.
 */
export type PluginUiServerBinding = string | string[];

/** Display modes a plugin page may request from the host. */
export const PLUGIN_UI_DISPLAY_MODES = ['inline', 'side', 'fullscreen'] as const;
export type PluginUiDisplayMode = (typeof PLUGIN_UI_DISPLAY_MODES)[number];
export const PLUGIN_UI_SIDE_HEIGHT = 640;
export const PLUGIN_UI_DISPLAY_MODE_SUFFIX = ':display-mode';

export type PluginUiPageProps = {
  title: string;
  html: string;
  /** Plugin that owns this surface; enables `call-tool` binding lookup. */
  plugin?: string;
  /** Surface id from the manifest; reported with write-back events. */
  surfaceId?: string;
  /** Per-surface MCP server binding (`ui.surfaces[].server`). */
  server?: PluginUiServerBinding;
  /** Tool names the manifest declares; these are approved without a click. */
  declaredTools?: string[];
  apiBaseUrl?: string;
  onClose?: () => void;
  onRefresh?: () => void;
  visible?: boolean;
  /** Conversation/session this page belongs to; gates streamed tool notifications. */
  sessionId?: string;
  /**
   * One live page handle inside a session. Session-scoped surfaces may have
   * several instances (e.g. two tool calls opening two documents); the id is
   * part of the widget-state key and of the host's `zcode/surface` context.
   */
  instanceId?: string;
  /** Display modes this host accepts. Defaults to inline/side/fullscreen. */
  displayModes?: readonly PluginUiDisplayMode[];
  /** Caller-pushed tool lifecycle events (used alongside runtime subscriptions). */
  toolEvents?: readonly McpAppToolEvent[];
};

export const PLUGIN_UI_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; " +
  "img-src data:; font-src data:; media-src data:; connect-src 'none'; " +
  "base-uri 'none'; form-action 'none'";

/** Sandboxed `srcdoc` documents have an opaque origin; browsers report it as `"null"`. */
export const PLUGIN_UI_SANDBOX_ORIGIN = 'null';
/** Upper bound for one page-to-host request, counted as UTF-8 bytes of JSON. */
export const PLUGIN_UI_MAX_MESSAGE_BYTES = 32 * 1024;
/** Protocol version echoed when the page does not request a specific one. */
export const MCP_APPS_PROTOCOL_VERSION = '2025-11-25';
export const PLUGIN_UI_MIN_HEIGHT = 180;
export const PLUGIN_UI_MAX_HEIGHT = 1200;
export const PLUGIN_UI_DEFAULT_HEIGHT = 320;
export const PLUGIN_UI_MAX_SERVER_NAME = 128;
export const PLUGIN_UI_MAX_SERVERS = 8;
export const PLUGIN_UI_MAX_URL_LENGTH = 4096;
/** One download may not exceed 1 MiB after decoding. */
export const PLUGIN_UI_MAX_DOWNLOAD_BYTES = 1024 * 1024;
export const PLUGIN_UI_MAX_SAMPLING_TOKENS = 2048;
export const PLUGIN_UI_MAX_SAMPLING_MESSAGES = 32;
export const PLUGIN_UI_MAX_ELICIT_FIELDS = 32;
export const PLUGIN_UI_MAX_ELICIT_MESSAGE_CHARS = 4000;
export const PLUGIN_UI_MAX_LOG_MESSAGE_CHARS = 4000;
export const PLUGIN_UI_MAX_LOG_DATA_BYTES = 16 * 1024;
export const PLUGIN_UI_MAX_WIDGET_STATE_BYTES = 64 * 1024;
export const PLUGIN_UI_RESOURCE_POLL_MS = 3000;
export const PLUGIN_UI_WIDGET_STATE_PREFIX = 'atlas:mcp-app:widget:';
export const PLUGIN_UI_MESSAGE_EVENT = 'atlas:mcp-app:ui/message';
export const PLUGIN_UI_CONTEXT_EVENT = 'atlas:mcp-app:ui/update-model-context';
export const PLUGIN_UI_LOG_LEVELS = [
  'debug', 'info', 'notice', 'warning', 'error', 'critical', 'alert', 'emergency',
] as const;
export type PluginUiLogLevel = (typeof PLUGIN_UI_LOG_LEVELS)[number];

/** Lower number = more severe; used to filter below the page's chosen level. */
const PLUGIN_UI_LOG_RANK: Record<PluginUiLogLevel, number> = {
  debug: 0, info: 1, notice: 2, warning: 3, error: 4, critical: 5, alert: 6, emergency: 7,
};

export const PLUGIN_UI_HOST_INFO = { name: 'Atlas', version: '1' } as const;

export const PLUGIN_UI_HOST_CAPABILITIES = {
  // Official MCP Apps keys only; the official SDK strips unknown top-level
  // keys, so ZCode extensions live under `experimental["zcode/…"]`.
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

/** Per-surface capabilities: a ZCode page discovers its panel id here. */
export function pluginUiHostCapabilities(
  surfaceId?: string, stateKey?: string, instanceId?: string,
): Record<string, unknown> {
  return {
    ...PLUGIN_UI_HOST_CAPABILITIES,
    experimental: {
      ...PLUGIN_UI_HOST_CAPABILITIES.experimental,
      ...(surfaceId
        ? {
          'zcode/surface': {
            id: surfaceId,
            ...(stateKey ? { stateKey } : {}),
            ...(instanceId ? { instanceId } : {}),
          },
        }
        : {}),
    },
  };
}

export type PluginUiRequest =
  | { type: 'atlas:message'; text: string; id?: string | number }
  | { type: 'atlas:update-context'; text: string; id?: string | number }
  | { type: 'atlas:call-tool'; name: string; args: Record<string, unknown>; id?: string | number };

export type PluginUiJsonRpcRequest = {
  jsonrpc: '2.0';
  id?: string | number;
  method: string;
  params: Record<string, unknown>;
};

export type PluginUiTool = {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
};

export type PluginUiDownload = {
  filename: string;
  href: string;
  bytes: number;
  mimeType: string;
};

export type PluginUiSamplingMessage = { role: 'user' | 'assistant'; content: string };

/** MCP `ModelPreferences` reduced to names and cost/speed/intelligence priorities. */
export type PluginUiModelPreferences = {
  hints?: Array<{ name: string }>;
  costPriority?: number;
  speedPriority?: number;
  intelligencePriority?: number;
};

export const PLUGIN_UI_MAX_MODEL_HINTS = 8;

/**
 * Keep only the MCP-spec model preference fields. Hints may carry only a model
 * name; endpoints, credentials and arbitrary routing metadata are dropped
 * before the request reaches the backend.
 */
export function normalizePluginUiModelPreferences(value: unknown): PluginUiModelPreferences | undefined {
  if (!isRecord(value)) return undefined;
  const normalized: PluginUiModelPreferences = {};
  if (Array.isArray(value.hints)) {
    const hints: Array<{ name: string }> = [];
    for (const raw of value.hints.slice(0, PLUGIN_UI_MAX_MODEL_HINTS)) {
      const name = typeof raw === 'string' ? raw.trim()
        : isRecord(raw) && typeof raw.name === 'string' ? raw.name.trim() : '';
      if (!name) continue;
      hints.push({ name: name.slice(0, 256) });
    }
    if (hints.length) normalized.hints = hints;
  }
  for (const key of ['costPriority', 'speedPriority', 'intelligencePriority'] as const) {
    const raw = value[key];
    if (typeof raw !== 'number' || !Number.isFinite(raw)) continue;
    normalized[key] = Math.max(0, Math.min(1, raw));
  }
  return Object.keys(normalized).length ? normalized : undefined;
}

export type PluginUiSamplingRequest = {
  messages: PluginUiSamplingMessage[];
  maxTokens: number;
  systemPrompt?: string;
  temperature?: number;
  stopSequences: string[];
  modelPreferences?: PluginUiModelPreferences;
};

export type PluginUiElicitField = {
  name: string;
  kind: 'string' | 'integer' | 'number' | 'boolean' | 'enum';
  title: string;
  description: string;
  required: boolean;
  choices: string[];
  minimum: number | null;
  maximum: number | null;
  pattern: string | null;
  secret: boolean;
};

export type PluginUiElicitSchema = {
  message: string;
  title: string;
  fields: PluginUiElicitField[];
  requestedSchema: Record<string, unknown>;
};

export type PluginUiLogRecord = {
  level: PluginUiLogLevel;
  logger: string;
  message: string;
  data?: Record<string, unknown>;
};

export type PluginUiRegisteredTool = {
  name: string;
  title: string;
  description: string;
  inputSchema: Record<string, unknown>;
  approved: boolean;
};

export type PluginUiResourceSubscription = { server: string; uri: string };

type PluginBindingRow = { name?: unknown; enabled?: unknown; mcp_servers?: unknown };

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function requestId(value: unknown): string | number | undefined {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined;
  return typeof value === 'string' && value.length > 0 && value.length <= 128 ? value : undefined;
}

function utf8Bytes(value: string): number {
  try {
    return new TextEncoder().encode(value).length;
  } catch {
    // TextEncoder is present in every Electron/Chromium renderer; this fallback
    // only exists for non-browser test environments.
    return value.length * 2;
  }
}

/** An invalid MCP Apps request; `code` is the JSON-RPC error code to return. */
export class PluginUiRpcError extends Error {
  readonly code: number;

  constructor(code: number, message: string) {
    super(message);
    this.name = 'PluginUiRpcError';
    this.code = code;
  }
}

/**
 * Validate one `message` event for the Atlas-native bridge. Returns `null` for
 * foreign origins, duplicate or unknown types, malformed fields and payloads
 * over the size limit. This is exported so the security rules can be tested
 * without a real Electron guest.
 */
export function parsePluginUiRequest(data: unknown, origin: string): PluginUiRequest | null {
  if (origin !== PLUGIN_UI_SANDBOX_ORIGIN) return null;
  if (!isRecord(data)) return null;
  let serialized: string;
  try {
    serialized = JSON.stringify(data);
  } catch {
    return null; // cyclic / BigInt payload
  }
  if (utf8Bytes(serialized) > PLUGIN_UI_MAX_MESSAGE_BYTES) return null;
  const id = requestId(data.id);
  if (data.type === 'atlas:message' || data.type === 'atlas:update-context') {
    if (typeof data.text !== 'string') return null;
    const text = data.text.trim();
    // An empty text request would create a placeholder "please look at the
    // attachment" message; plugin pages have no attachments, so reject it.
    if (!text) return null;
    return { type: data.type, text, ...(id === undefined ? {} : { id }) };
  }
  if (data.type === 'atlas:call-tool') {
    if (typeof data.name !== 'string') return null;
    const name = data.name.trim();
    if (!name || name.length > 256) return null;
    const rawArgs = data.args ?? data.arguments;
    if (rawArgs !== undefined && (!isRecord(rawArgs))) return null;
    return { type: 'atlas:call-tool', name, args: rawArgs === undefined ? {} : rawArgs, ...(id === undefined ? {} : { id }) };
  }
  return null;
}

/** True when a message declares the MCP Apps JSON-RPC envelope. */
export function isPluginUiJsonRpcMessage(data: unknown): boolean {
  return isRecord(data) && typeof data.jsonrpc === 'string';
}

/**
 * Validate one MCP Apps JSON-RPC message from the guest. Notifications (no
 * `id`) are accepted; requests need a string/number id. Foreign origins,
 * malformed envelopes and oversized payloads return `null`.
 */
export function parsePluginUiJsonRpc(data: unknown, origin: string): PluginUiJsonRpcRequest | null {
  if (origin !== PLUGIN_UI_SANDBOX_ORIGIN) return null;
  if (!isRecord(data) || data.jsonrpc !== '2.0') return null;
  if (typeof data.method !== 'string') return null;
  const method = data.method.trim();
  if (!method || method.length > 128) return null;
  let serialized: string;
  try {
    serialized = JSON.stringify(data);
  } catch {
    return null;
  }
  if (utf8Bytes(serialized) > PLUGIN_UI_MAX_MESSAGE_BYTES) return null;
  if (data.id !== undefined && requestId(data.id) === undefined) return null;
  if (data.params !== undefined && !isRecord(data.params)) return null;
  const id = requestId(data.id);
  return {
    jsonrpc: '2.0',
    ...(id === undefined ? {} : { id }),
    method,
    params: isRecord(data.params) ? data.params : {},
  };
}

/** Normalise the per-surface `server` binding to unique, bounded names. */
export function normalizeSurfaceServers(server?: PluginUiServerBinding): string[] {
  const raw: unknown[] = typeof server === 'string' ? [server] : Array.isArray(server) ? server : [];
  const names: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const name = item.trim().slice(0, PLUGIN_UI_MAX_SERVER_NAME);
    if (!name || names.includes(name)) continue;
    names.push(name);
    if (names.length >= PLUGIN_UI_MAX_SERVERS) break;
  }
  return names;
}

/**
 * Resolve the one MCP server a request targets. A page naming a server may
 * select any server the surface binds; otherwise exactly one binding is
 * required. Zero or multiple bindings produce an explicit error instead of a
 * guessed target.
 */
export function resolvePluginSurfaceServer(servers: string[], requested: unknown): string {
  const requestedName = typeof requested === 'string'
    ? requested.trim().slice(0, PLUGIN_UI_MAX_SERVER_NAME)
    : '';
  if (requestedName) {
    if (servers.includes(requestedName)) return requestedName;
    if (!servers.length) {
      throw new PluginUiRpcError(-32602, t(`插件页面没有声明 MCP server，不能调用「${requestedName}」。`));
    }
    throw new PluginUiRpcError(
      -32602,
      t(`server 不在页面绑定列表中：${requestedName}（可选：${servers.join('、')}）。`),
    );
  }
  if (servers.length === 1) return servers[0];
  if (!servers.length) {
    throw new PluginUiRpcError(-32602, t("插件页面没有声明 MCP server，宿主无法确定调用目标。"));
  }
  throw new PluginUiRpcError(
    -32602,
    t(`插件页面绑定了多个 MCP server（${servers.join('、')}），请在请求参数中指定 server。`),
  );
}

/** Strip the legacy `server__tool` qualification from a tool name. */
function bareToolName(name: string, server: string): string {
  const prefix = `${server}__`;
  return name.startsWith(prefix) ? name.slice(prefix.length) : name;
}

/** Accept both the manager's name-only rows and full tool descriptors. */
export function normalizePluginUiTool(entry: unknown, server: string): PluginUiTool | null {
  const emptySchema = (): Record<string, unknown> => ({ type: 'object', properties: {} });
  if (typeof entry === 'string') {
    const name = bareToolName(entry.trim(), server).slice(0, 256);
    return name ? { name, description: '', inputSchema: emptySchema() } : null;
  }
  if (!isRecord(entry) || typeof entry.name !== 'string') return null;
  const name = bareToolName(entry.name.trim(), server).slice(0, 256);
  if (!name) return null;
  const schema = [entry.inputSchema, entry.input_schema, entry.parameters]
    .find((value): value is Record<string, unknown> => isRecord(value));
  return {
    name,
    description: typeof entry.description === 'string' ? entry.description.slice(0, 2000) : '',
    inputSchema: schema ? { ...schema } : emptySchema(),
  };
}

function pluginUiContentBlockText(block: unknown): string {
  if (typeof block === 'string') return block;
  if (!isRecord(block)) return '';
  if (typeof block.text === 'string') return block.text;
  if (typeof block.content === 'string') return block.content;
  if (Array.isArray(block.content)) return pluginUiContentText(block.content);
  if (isRecord(block.resource) && typeof block.resource.text === 'string') return block.resource.text;
  return '';
}

/** Flatten MCP content blocks (or a plain string) into the chat text bridge. */
export function pluginUiContentText(content: unknown): string {
  if (typeof content === 'string') return content.trim();
  if (Array.isArray(content)) {
    return content.map(pluginUiContentBlockText).filter((text) => text.trim()).join('\n').trim();
  }
  return pluginUiContentBlockText(content).trim();
}

/** Only http(s) links may leave the sandboxed page. */
export function pluginUiOpenLinkTarget(params: Record<string, unknown>): string {
  const raw = params.url;
  if (typeof raw !== 'string' || !raw.trim() || raw.length > PLUGIN_UI_MAX_URL_LENGTH) {
    throw new PluginUiRpcError(-32602, t("ui/open-link 需要有效的 url。"));
  }
  let url: URL;
  try {
    url = new URL(raw.trim());
  } catch {
    throw new PluginUiRpcError(-32602, t("ui/open-link 的 url 无法解析。"));
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new PluginUiRpcError(-32602, t("ui/open-link 只允许 http(s) 链接。"));
  }
  return url.toString();
}

/** Parse a response to a host-initiated page request (`tools/list`/`tools/call`). */
export type PluginUiJsonRpcResponse = {
  id: string | number;
  result?: unknown;
  error?: { code: number; message: string };
};

export function parsePluginUiJsonRpcResponse(
  data: unknown, origin: string,
): PluginUiJsonRpcResponse | null {
  if (origin !== PLUGIN_UI_SANDBOX_ORIGIN) return null;
  if (!isRecord(data) || data.jsonrpc !== '2.0' || typeof data.method === 'string') return null;
  const id = requestId(data.id);
  if (id === undefined) return null;
  try {
    if (utf8Bytes(JSON.stringify(data)) > PLUGIN_UI_MAX_MESSAGE_BYTES) return null;
  } catch {
    return null;
  }
  if (data.error !== undefined) {
    if (!isRecord(data.error)) return null;
    return {
      id,
      error: {
        code: typeof data.error.code === 'number' ? data.error.code : -32000,
        message: (typeof data.error.message === 'string' ? data.error.message : 'Page request failed.')
          .slice(0, 300),
      },
    };
  }
  if (!('result' in data)) return null;
  return { id, result: data.result };
}

function textContent(value: unknown): string {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    return value
      .map((part) => (isRecord(part) && typeof part.text === 'string' ? part.text : ''))
      .filter(Boolean)
      .join('\n');
  }
  return '';
}

function positiveInteger(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return null;
  return Math.floor(value);
}

function finiteNumber(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return value;
}

/** Validate and bound one `sampling/createMessage` request from the page. */
export function parsePluginUiSamplingParams(params: Record<string, unknown>): PluginUiSamplingRequest {
  const rawMessages = params.messages;
  if (!Array.isArray(rawMessages) || rawMessages.length === 0
    || rawMessages.length > PLUGIN_UI_MAX_SAMPLING_MESSAGES) {
    throw new PluginUiRpcError(-32602, t(`sampling/createMessage 需要 1-${PLUGIN_UI_MAX_SAMPLING_MESSAGES} 条消息。`));
  }
  const messages: PluginUiSamplingMessage[] = [];
  for (const raw of rawMessages) {
    if (!isRecord(raw) || (raw.role !== 'user' && raw.role !== 'assistant')) {
      throw new PluginUiRpcError(-32602, t("sampling 消息角色必须是 user 或 assistant。"));
    }
    const content = textContent(raw.content).trim();
    if (!content) throw new PluginUiRpcError(-32602, t("sampling 消息需要非空文本内容。"));
    messages.push({ role: raw.role, content });
  }
  const maxTokensRaw = params.maxTokens ?? params.max_tokens ?? 1024;
  const maxTokens = positiveInteger(maxTokensRaw);
  if (maxTokens === null) throw new PluginUiRpcError(-32602, t("sampling maxTokens 必须是正整数。"));
  const systemPrompt = params.systemPrompt ?? params.system_prompt;
  if (systemPrompt !== undefined && (typeof systemPrompt !== 'string'
    || systemPrompt.length > PLUGIN_UI_MAX_MESSAGE_BYTES)) {
    throw new PluginUiRpcError(-32602, t("sampling systemPrompt 必须是字符串。"));
  }
  const temperature = params.temperature;
  let parsedTemperature: number | undefined;
  if (temperature !== undefined) {
    const parsed = finiteNumber(temperature);
    if (parsed === null || parsed < 0 || parsed > 2) {
      throw new PluginUiRpcError(-32602, t("sampling temperature 必须在 0-2 之间。"));
    }
    parsedTemperature = parsed;
  }
  const rawStop = params.stopSequences ?? params.stop_sequences;
  const stopSequences: string[] = [];
  if (rawStop !== undefined) {
    if (!Array.isArray(rawStop) || rawStop.length > 16
      || rawStop.some((item) => typeof item !== 'string' || item.length > 200)) {
      throw new PluginUiRpcError(-32602, t("sampling stopSequences 必须是最多 16 个短字符串。"));
    }
    stopSequences.push(...rawStop as string[]);
  }
  const modelPreferences = params.modelPreferences ?? params.model_preferences;
  if (modelPreferences !== undefined && !isRecord(modelPreferences)) {
    throw new PluginUiRpcError(-32602, t("sampling modelPreferences 必须是对象。"));
  }
  const normalizedPreferences = isRecord(modelPreferences)
    ? normalizePluginUiModelPreferences(modelPreferences) : undefined;
  return {
    messages,
    maxTokens: Math.min(maxTokens, PLUGIN_UI_MAX_SAMPLING_TOKENS),
    ...(typeof systemPrompt === 'string' && systemPrompt ? { systemPrompt } : {}),
    ...(parsedTemperature === undefined ? {} : { temperature: parsedTemperature }),
    stopSequences,
    ...(normalizedPreferences === undefined ? {} : { modelPreferences: normalizedPreferences }),
  };
}

function elicitField(rawName: string, raw: unknown, required: boolean): PluginUiElicitField {
  if (!isRecord(raw)) throw new PluginUiRpcError(-32602, t(`字段 ${rawName} 的定义无效。`));
  let kind: PluginUiElicitField['kind'];
  let choices: string[] = [];
  if (Array.isArray(raw.enum)) {
    kind = 'enum';
    choices = raw.enum.map((item) => String(item)).slice(0, 64);
  } else if (Array.isArray(raw.oneOf)) {
    kind = 'enum';
    choices = raw.oneOf
      .map((item) => (isRecord(item) && item.const !== undefined ? String(item.const) : ''))
      .filter(Boolean)
      .slice(0, 64);
  } else if (raw.type === 'string' || raw.type === 'integer' || raw.type === 'number'
    || raw.type === 'boolean') {
    kind = raw.type;
  } else {
    throw new PluginUiRpcError(-32602, t(`字段 ${rawName} 的类型不受支持。`));
  }
  if (kind === 'enum' && !choices.length) {
    throw new PluginUiRpcError(-32602, t(`字段 ${rawName} 的枚举为空。`));
  }
  const minimum = finiteNumber(raw.minimum);
  const maximum = finiteNumber(raw.maximum);
  if (minimum !== null && maximum !== null && minimum > maximum) {
    throw new PluginUiRpcError(-32602, t(`字段 ${rawName} 的最小值大于最大值。`));
  }
  const pattern = typeof raw.pattern === 'string' ? raw.pattern : null;
  if (pattern !== null) {
    try { new RegExp(pattern); } catch { throw new PluginUiRpcError(-32602, t(`字段 ${rawName} 的正则无效。`)); }
  }
  return {
    name: rawName.slice(0, 128),
    kind,
    title: typeof raw.title === 'string' ? raw.title.slice(0, 256) : '',
    description: typeof raw.description === 'string' ? raw.description.slice(0, 1000) : '',
    required,
    choices,
    minimum,
    maximum,
    pattern,
    secret: raw.format === 'password',
  };
}

/** Parse one `elicitation/create` requested schema into renderable fields. */
export function parsePluginUiElicitParams(params: Record<string, unknown>): PluginUiElicitSchema {
  const message = typeof params.message === 'string' ? params.message.trim() : '';
  if (!message || message.length > PLUGIN_UI_MAX_ELICIT_MESSAGE_CHARS) {
    throw new PluginUiRpcError(-32602, t("elicitation/create 需要有效的 message。"));
  }
  const requestedSchema = params.requestedSchema ?? params.requested_schema;
  if (!isRecord(requestedSchema) || requestedSchema.type !== 'object') {
    throw new PluginUiRpcError(-32602, t("elicitation 需要 type=object 的 requestedSchema。"));
  }
  const properties = isRecord(requestedSchema.properties) ? requestedSchema.properties : {};
  const requiredRaw = Array.isArray(requestedSchema.required) ? requestedSchema.required : [];
  const required = new Set(requiredRaw.filter((item): item is string => typeof item === 'string'));
  for (const name of required) {
    if (!(name in properties)) throw new PluginUiRpcError(-32602, t(`required 字段 ${name} 不存在。`));
  }
  const entries = Object.entries(properties);
  if (entries.length > PLUGIN_UI_MAX_ELICIT_FIELDS) {
    throw new PluginUiRpcError(-32602, t(`elicitation 字段超过 ${PLUGIN_UI_MAX_ELICIT_FIELDS} 个上限。`));
  }
  return {
    message,
    title: typeof requestedSchema.title === 'string' ? requestedSchema.title.slice(0, 256) : '',
    fields: entries.map(([name, raw]) => elicitField(name, raw, required.has(name))),
    requestedSchema: { ...requestedSchema },
  };
}

/** Validate the user's answered form; values never appear in error text. */
export function validatePluginUiElicitContent(
  schema: PluginUiElicitSchema, values: Record<string, unknown>,
): Record<string, unknown> {
  const cleaned: Record<string, unknown> = {};
  for (const field of schema.fields) {
    const value = values[field.name];
    if (value === undefined || value === null || value === '') {
      if (field.required) throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」必填。`));
      continue;
    }
    if (field.kind === 'boolean') {
      if (typeof value !== 'boolean') throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」必须是布尔值。`));
      cleaned[field.name] = value;
      continue;
    }
    if (field.kind === 'string') {
      if (typeof value !== 'string') throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」必须是字符串。`));
      if (field.pattern !== null && !new RegExp(field.pattern).test(value)) {
        throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」不符合要求的格式。`));
      }
      cleaned[field.name] = value;
      continue;
    }
    if (field.kind === 'enum') {
      const text = String(value);
      if (!field.choices.includes(text)) {
        throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」不是允许的选项。`));
      }
      cleaned[field.name] = text;
      continue;
    }
    const number = typeof value === 'number' ? value : Number(value);
    if (!Number.isFinite(number) || (field.kind === 'integer' && !Number.isInteger(number))) {
      throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」必须是${field.kind === 'integer' ? '整数' : '数字'}。`));
    }
    if (field.minimum !== null && number < field.minimum) {
      throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」低于最小值。`));
    }
    if (field.maximum !== null && number > field.maximum) {
      throw new PluginUiRpcError(-32602, t(`字段「${field.title || field.name}」高于最大值。`));
    }
    cleaned[field.name] = number;
  }
  return cleaned;
}

/** Validate one app log record; the backend scrubs and bounds it again. */
export function parsePluginUiLogParams(params: Record<string, unknown>): PluginUiLogRecord {
  const levelRaw = typeof params.level === 'string' ? params.level.toLowerCase() : 'info';
  if (!(PLUGIN_UI_LOG_LEVELS as readonly string[]).includes(levelRaw)) {
    throw new PluginUiRpcError(-32602, t(`未知日志级别：${levelRaw}。`));
  }
  const logger = typeof params.logger === 'string' ? params.logger.slice(0, 128) : '';
  const rawData = params.data;
  let message = '';
  let data: Record<string, unknown> | undefined;
  if (typeof rawData === 'string') {
    message = rawData;
  } else if (isRecord(rawData)) {
    data = { ...rawData };
    if (typeof rawData.message === 'string') message = rawData.message;
    else message = JSON.stringify(rawData);
  } else if (rawData !== undefined && rawData !== null) {
    message = String(rawData);
  }
  if (!message.trim()) throw new PluginUiRpcError(-32602, t("notifications/message 需要非空日志内容。"));
  message = message.slice(0, PLUGIN_UI_MAX_LOG_MESSAGE_CHARS);
  if (data !== undefined) {
    try {
      if (utf8Bytes(JSON.stringify(data)) > PLUGIN_UI_MAX_LOG_DATA_BYTES) {
        data = { truncated: true };
      }
    } catch {
      data = { truncated: true };
    }
  }
  return { level: levelRaw as PluginUiLogLevel, logger, message, ...(data ? { data } : {}) };
}

/** True when a record at `level` should be forwarded at `threshold`. */
export function pluginUiLogLevelVisible(level: PluginUiLogLevel, threshold: PluginUiLogLevel): boolean {
  return PLUGIN_UI_LOG_RANK[level] >= PLUGIN_UI_LOG_RANK[threshold];
}

export function pluginUiWidgetStateKey(
  plugin: string | undefined, surfaceId: string | undefined, servers: string[],
  instanceId?: string,
): string {
  const scope = instanceId ? `:instance=${instanceId}` : '';
  return `${PLUGIN_UI_WIDGET_STATE_PREFIX}${plugin || 'plugin'}:${surfaceId || 'surface'}:${servers.join(',')}${scope}`;
}

export function loadPluginUiWidgetState(key: string): unknown {
  try {
    const raw = window.localStorage.getItem(key);
    return raw === null ? undefined : JSON.parse(raw);
  } catch {
    return undefined;
  }
}

export function savePluginUiWidgetState(key: string, state: unknown): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(state));
  } catch {
    // Storage is best-effort; the in-memory state still drives this mount.
  }
}

export function pluginUiDisplayModeStorageKey(widgetStateKey: string): string {
  return `${widgetStateKey}${PLUGIN_UI_DISPLAY_MODE_SUFFIX}`;
}

export function loadPluginUiDisplayMode(widgetStateKey: string): PluginUiDisplayMode {
  try {
    return parseMcpAppDisplayMode(window.localStorage.getItem(pluginUiDisplayModeStorageKey(widgetStateKey))) ?? 'inline';
  } catch {
    return 'inline';
  }
}

export function savePluginUiDisplayMode(widgetStateKey: string, mode: PluginUiDisplayMode): void {
  try {
    window.localStorage.setItem(pluginUiDisplayModeStorageKey(widgetStateKey), mode);
  } catch {
    // Best-effort; the live layout already switched.
  }
}

/** Release the widget-state session cache and display-mode preference for one surface. */
export function clearPluginUiWidgetSession(widgetStateKey: string): void {
  try {
    window.localStorage.removeItem(widgetStateKey);
    window.localStorage.removeItem(pluginUiDisplayModeStorageKey(widgetStateKey));
  } catch {
    // Nothing to release when storage is unavailable.
  }
}

export type PluginUiResourceEvent = {
  event_id?: unknown;
  server?: unknown;
  uri?: unknown;
  kind?: unknown;
};

/** Select the new resource events that match one active subscription. */
export function collectPluginUiResourceUpdates(
  events: readonly PluginUiResourceEvent[],
  subscriptions: readonly PluginUiResourceSubscription[],
  seen: Set<string>,
): Array<{ server: string; uri: string; eventId: string }> {
  const updates: Array<{ server: string; uri: string; eventId: string }> = [];
  for (const event of events) {
    const server = typeof event.server === 'string' ? event.server : '';
    const uri = typeof event.uri === 'string' ? event.uri : '';
    if (!server || !uri) continue;
    const key = `${server}\u0000${uri}`;
    if (!subscriptions.some((item) => `${item.server}\u0000${item.uri}` === key)) continue;
    const eventId = typeof event.event_id === 'string'
      ? event.event_id
      : `${server}:${uri}:${typeof event.kind === 'string' ? event.kind : 'changed'}`;
    if (seen.has(eventId)) continue;
    seen.add(eventId);
    updates.push({ server, uri, eventId });
  }
  return updates;
}

/** Normalise one page-registered tool descriptor; names stay bounded. */
export function normalizePluginUiPageTool(entry: unknown): PluginUiRegisteredTool | null {
  const raw = isRecord(entry) && isRecord(entry.tool) ? entry.tool : entry;
  if (!isRecord(raw) || typeof raw.name !== 'string') return null;
  const name = raw.name.trim().slice(0, 256);
  if (!name) return null;
  const inputSchema = [raw.inputSchema, raw.input_schema, raw.parameters]
    .find((value): value is Record<string, unknown> => isRecord(value));
  return {
    name,
    title: typeof raw.title === 'string' ? raw.title.slice(0, 256) : '',
    description: typeof raw.description === 'string' ? raw.description.slice(0, 2000) : '',
    inputSchema: inputSchema ? { ...inputSchema } : { type: 'object', properties: {} },
    approved: false,
  };
}

/** Downloads are limited to inert document/image types; SVG and HTML are excluded. */
export const PLUGIN_UI_DOWNLOAD_TYPES = new Set([
  'text/plain',
  'text/markdown',
  'text/csv',
  'text/tab-separated-values',
  'application/json',
  'application/pdf',
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
]);

const DOWNLOAD_EXTENSION: Record<string, string> = {
  'text/plain': 'txt',
  'text/markdown': 'md',
  'text/csv': 'csv',
  'text/tab-separated-values': 'tsv',
  'application/json': 'json',
  'application/pdf': 'pdf',
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
};

function normalizeMimeType(value: unknown): string {
  if (typeof value !== 'string') return '';
  return value.split(';', 1)[0].trim().toLowerCase();
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = '';
  const chunk = 0x8000;
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunk));
  }
  // btoa exists in every Electron renderer; tests using happy-dom get it too.
  return btoa(binary);
}

function base64DecodedBytes(data: string): number {
  const compact = data.replace(/\s+/g, '');
  if (!compact) return 0;
  const padding = compact.endsWith('==') ? 2 : compact.endsWith('=') ? 1 : 0;
  return Math.max(0, Math.floor((compact.length * 3) / 4) - padding);
}

function sanitizeDownloadFilename(value: unknown, mimeType: string): string {
  const extension = DOWNLOAD_EXTENSION[mimeType] ?? 'txt';
  const fallback = `plugin-download.${extension}`;
  if (typeof value !== 'string') return fallback;
  const name = value.trim()
    .replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_')
    .replace(/^\.+/, '')
    .slice(0, 120);
  return name || fallback;
}

function downloadPayload(params: Record<string, unknown>): { mimeType: string; text?: string; base64?: string } {
  const direct = params.url;
  if (typeof direct === 'string') {
    if (direct.length > PLUGIN_UI_MAX_URL_LENGTH) {
      throw new PluginUiRpcError(-32602, t("ui/download-file 的 data URL 过长。"));
    }
    const match = /^data:([^,]*),(.*)$/s.exec(direct);
    if (!match) throw new PluginUiRpcError(-32602, t("ui/download-file 的 url 必须是 data URL。"));
    const meta = match[1];
    const mimeType = normalizeMimeType(meta.split(';', 1)[0]) || 'text/plain';
    if (!meta.split(';').includes('base64')) {
      return { mimeType, text: decodeURIComponent(match[2]) };
    }
    return { mimeType, base64: match[2] };
  }
  const rawContents = Array.isArray(params.contents) ? params.contents : [params.resource ?? params];
  const first = rawContents[0];
  if (!isRecord(first)) throw new PluginUiRpcError(-32602, t("ui/download-file 缺少 contents。"));
  const resource = isRecord(first.resource) ? first.resource : first;
  const mimeType = normalizeMimeType(
    resource.mimeType ?? resource.mime_type ?? params.mimeType ?? params.mime_type,
  ) || (typeof resource.text === 'string' ? 'text/plain' : '');
  if (typeof resource.text === 'string') return { mimeType, text: resource.text };
  if (typeof resource.blob === 'string') return { mimeType, base64: resource.blob };
  if (typeof first.text === 'string') return { mimeType: mimeType || 'text/plain', text: first.text };
  if (typeof first.blob === 'string') return { mimeType, base64: first.blob };
  throw new PluginUiRpcError(-32602, t("ui/download-file 需要 text 或 blob 内容。"));
}

/** Build a bounded, allow-listed data-URL download from one MCP content item. */
export function parsePluginUiDownload(params: Record<string, unknown>): PluginUiDownload {
  const payload = downloadPayload(params);
  const mimeType = payload.mimeType;
  if (!PLUGIN_UI_DOWNLOAD_TYPES.has(mimeType)) {
    throw new PluginUiRpcError(-32602, t(`ui/download-file 不支持的类型：${mimeType || '未知'}。`));
  }
  let base64: string;
  let bytes: number;
  if (payload.base64 !== undefined) {
    const compact = payload.base64.replace(/\s+/g, '');
    if (!/^[A-Za-z0-9+/=]*$/.test(compact)) {
      throw new PluginUiRpcError(-32602, t("ui/download-file 的 blob 不是有效的 base64。"));
    }
    try {
      atob(compact);
    } catch {
      throw new PluginUiRpcError(-32602, t("ui/download-file 的 blob 不是有效的 base64。"));
    }
    bytes = base64DecodedBytes(compact);
    base64 = compact;
  } else {
    const text = payload.text ?? '';
    bytes = utf8Bytes(text);
    base64 = bytesToBase64(new TextEncoder().encode(text));
  }
  if (bytes > PLUGIN_UI_MAX_DOWNLOAD_BYTES) {
    throw new PluginUiRpcError(-32602, t(`ui/download-file 超过 ${PLUGIN_UI_MAX_DOWNLOAD_BYTES} 字节上限。`));
  }
  return {
    filename: sanitizeDownloadFilename(params.filename ?? params.name, mimeType),
    href: `data:${mimeType};base64,${base64}`,
    bytes,
    mimeType,
  };
}

function clampHeight(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return Math.max(PLUGIN_UI_MIN_HEIGHT, Math.min(PLUGIN_UI_MAX_HEIGHT, Math.round(value)));
}

function triggerDownload(download: PluginUiDownload): void {
  const anchor = document.createElement('a');
  anchor.href = download.href;
  anchor.download = download.filename;
  anchor.rel = 'noopener noreferrer';
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

type JsonRpcReply = { result: unknown } | { error: { code: number; message: string } };

/**
 * Resolve the one MCP server the plugin declares. The manifest surface itself
 * may now name a server (`ui.surfaces[].server`), so this plugin-level helper
 * is only used by the legacy `atlas:call-tool` bridge: it binds when the plugin
 * declares exactly one server. Zero or multiple servers produce an explicit
 * error instead of a guessed target.
 */
export async function resolvePluginToolServer(apiBaseUrl: string, plugin: string): Promise<string> {
  const body = await api<{ plugins?: PluginBindingRow[] }>(apiBaseUrl, '/api/plugins');
  const row = (body.plugins ?? []).find((entry) => entry.name === plugin);
  if (!row) throw new Error(t(`插件不存在：${plugin}`));
  if (row.enabled === false) throw new Error(t(`插件已停用：${plugin}`));
  const servers = Array.isArray(row.mcp_servers)
    ? [...new Set(row.mcp_servers.filter((name): name is string => typeof name === 'string' && name.length > 0))]
    : [];
  if (!servers.length) throw new Error(t(`插件「${plugin}」未声明 MCP 服务器，页面不能调用工具。`));
  if (servers.length > 1) {
    throw new Error(t(`插件「${plugin}」声明了多个 MCP 服务器（${servers.join('、')}），页面无法确定调用哪个服务。`));
  }
  return servers[0];
}

async function postMcpAppTool(
  apiBaseUrl: string,
  server: string,
  name: string,
  args: Record<string, unknown>,
): Promise<{ server: string; result: unknown }> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 20_000);
  try {
    const body = await api<{ result?: unknown }>(apiBaseUrl, '/api/mcp/apps/tools/call', {
      method: 'POST',
      json: { server_name: server, name, arguments: args },
      signal: controller.signal,
    });
    return { server, result: body?.result };
  } catch (error) {
    if (controller.signal.aborted) throw new Error(t("工具调用超时（20 秒）。"));
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

async function postMcpAppSampling(
  apiBaseUrl: string,
  server: string,
  request: PluginUiSamplingRequest,
): Promise<unknown> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 65_000);
  try {
    return await api<unknown>(apiBaseUrl, '/api/mcp/apps/sample', {
      method: 'POST',
      json: {
        server_name: server,
        messages: request.messages,
        max_tokens: request.maxTokens,
        ...(request.systemPrompt === undefined ? {} : { system_prompt: request.systemPrompt }),
        ...(request.temperature === undefined ? {} : { temperature: request.temperature }),
        stop_sequences: request.stopSequences,
        ...(request.modelPreferences === undefined ? {} : { model_preferences: request.modelPreferences }),
      },
      signal: controller.signal,
    });
  } catch (error) {
    if (controller.signal.aborted) throw new Error(t("模型采样超时（65 秒）。"));
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

type ElicitCreateResult = {
  request_id?: string;
  action?: string;
  message?: string;
  fields?: PluginUiElicitField[];
  requested_schema?: Record<string, unknown>;
};

async function postMcpAppElicit(
  apiBaseUrl: string,
  server: string,
  schema: PluginUiElicitSchema,
): Promise<ElicitCreateResult> {
  return api<ElicitCreateResult>(apiBaseUrl, '/api/mcp/apps/elicit', {
    method: 'POST',
    json: {
      server_name: server,
      message: schema.message,
      requested_schema: schema.requestedSchema,
    },
  });
}

async function postMcpAppLog(
  apiBaseUrl: string,
  server: string,
  record: PluginUiLogRecord,
): Promise<void> {
  await api(apiBaseUrl, '/api/mcp/apps/log', {
    method: 'POST',
    json: {
      server_name: server,
      level: record.level,
      ...(record.logger ? { logger: record.logger } : {}),
      message: record.message,
      ...(record.data ? { data: record.data } : {}),
    },
  });
}

async function postMcpAppSubscription(
  apiBaseUrl: string, server: string, uri: string, subscribe: boolean,
): Promise<void> {
  await api(apiBaseUrl, subscribe ? '/api/mcp/apps/resources/subscribe' : '/api/mcp/apps/resources/unsubscribe', {
    method: 'POST',
    json: { server_name: server, uri },
  });
}

async function callBoundTool(
  apiBaseUrl: string,
  plugin: string,
  name: string,
  args: Record<string, unknown>,
): Promise<{ server: string; result: unknown }> {
  const server = await resolvePluginToolServer(apiBaseUrl, plugin);
  return postMcpAppTool(apiBaseUrl, server, name, args);
}

async function listServerTools(apiBaseUrl: string, server: string): Promise<PluginUiTool[]> {
  type ToolRows = { tools?: unknown[]; visible_tools?: unknown[] };
  let rows: unknown[] = [];
  try {
    const body = await api<ToolRows>(
      apiBaseUrl,
      `/api/mcp/manager/servers/${encodeURIComponent(server)}/tools`,
    );
    rows = Array.isArray(body.tools) ? body.tools
      : Array.isArray(body.visible_tools) ? body.visible_tools : [];
  } catch (error) {
    // The manager route exposes tool names only. Older deployments (and the
    // legacy `/api/tools` catalog) may not have it; fall back to the catalog,
    // which carries descriptions and input schemas.
    const message = error instanceof Error ? error.message : String(error);
    if (!message.startsWith('HTTP 404')) throw error;
    const body = await api<{ tools?: unknown[] }>(apiBaseUrl, '/api/tools');
    rows = Array.isArray(body.tools)
      ? body.tools.filter((row) => isRecord(row) && row.server === server)
      : [];
  }
  const tools: PluginUiTool[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const tool = normalizePluginUiTool(row, server);
    if (!tool || seen.has(tool.name)) continue;
    seen.add(tool.name);
    tools.push(tool);
    if (tools.length >= 512) break;
  }
  return tools;
}

async function readMcpResource(apiBaseUrl: string, server: string, uri: string): Promise<unknown[]> {
  const body = await api<{ contents?: unknown[] }>(apiBaseUrl, '/api/mcp/resources/read', {
    method: 'POST',
    json: { server_name: server, uri },
  });
  return Array.isArray(body.contents) ? body.contents : [];
}

async function listMcpResources(
  apiBaseUrl: string, server: string, cursor?: string,
): Promise<{ resources: unknown[]; nextCursor?: string }> {
  const suffix = cursor ? `?cursor=${encodeURIComponent(cursor)}` : '';
  const body = await api<{ resources?: unknown[]; nextCursor?: string }>(
    apiBaseUrl,
    `/api/mcp/manager/servers/${encodeURIComponent(server)}/resources${suffix}`,
  );
  return {
    resources: Array.isArray(body.resources) ? body.resources : [],
    ...(typeof body.nextCursor === 'string' ? { nextCursor: body.nextCursor } : {}),
  };
}

async function listMcpResourceTemplates(
  apiBaseUrl: string, server: string, cursor?: string,
): Promise<{ resourceTemplates: unknown[]; nextCursor?: string }> {
  const suffix = cursor ? `?cursor=${encodeURIComponent(cursor)}` : '';
  const body = await api<{ resourceTemplates?: unknown[]; nextCursor?: string }>(
    apiBaseUrl,
    `/api/mcp/manager/servers/${encodeURIComponent(server)}/resource-templates${suffix}`,
  );
  return {
    resourceTemplates: Array.isArray(body.resourceTemplates) ? body.resourceTemplates : [],
    ...(typeof body.nextCursor === 'string' ? { nextCursor: body.nextCursor } : {}),
  };
}

/** Inject the same policy the backend sends, since `srcdoc` does not inherit it. */
export function constrainPluginHtml(html: string): string {
  const meta = `<meta http-equiv="Content-Security-Policy" content="${PLUGIN_UI_CSP.replaceAll('"', '&quot;')}">`;
  return /<head(?:\s[^>]*)?>/i.test(html)
    ? html.replace(/<head(?:\s[^>]*)?>/i, (head) => `${head}${meta}`)
    : `${meta}${html}`;
}

function ElicitFieldInput({
  field, value, onChange,
}: {
  field: PluginUiElicitField;
  value: unknown;
  onChange: (value: unknown) => void;
}) {
  const label = field.title || field.name;
  const common = {
    'aria-label': `表单字段 ${label}`,
    className: 'h-8 rounded-lg bg-canvas px-2.5 text-[12px] text-fg',
  } as const;
  if (field.kind === 'boolean') {
    return <label className="flex items-center gap-2 text-[12px] text-fg-2">
      <input type="checkbox" aria-label={t(`表单字段 ${label}`)} checked={value === true}
        onChange={(event) => onChange(event.currentTarget.checked)} />
      {label}{field.required ? ' *' : ''}
      {field.description ? <span className="text-[10.5px] text-fg-3">{field.description}</span> : null}
    </label>;
  }
  if (field.kind === 'enum') {
    return <label className="grid gap-1 text-[11.5px] text-fg-2">{label}{field.required ? ' *' : ''}
      <select {...common} value={typeof value === 'string' ? value : ''}
        onChange={(event) => onChange(event.currentTarget.value)}>
        <option value="">{t(`请选择`)}</option>
        {field.choices.map((choice) => <option key={choice} value={choice}>{choice}</option>)}
      </select>
      {field.description ? <span className="text-[10.5px] text-fg-3">{field.description}</span> : null}
    </label>;
  }
  return <label className="grid gap-1 text-[11.5px] text-fg-2">{label}{field.required ? ' *' : ''}
    <input
      {...common}
      type={field.secret ? 'password' : field.kind === 'string' ? 'text' : 'number'}
      min={field.minimum ?? undefined}
      max={field.maximum ?? undefined}
      step={field.kind === 'integer' ? 1 : field.kind === 'number' ? 'any' : undefined}
      value={typeof value === 'string' || typeof value === 'number' ? value : ''}
      onChange={(event) => onChange(event.currentTarget.value)}
    />
    {field.description ? <span className="text-[10.5px] text-fg-3">{field.description}</span> : null}
  </label>;
}

export function PluginUiPage({
  title,
  html,
  plugin,
  surfaceId,
  server,
  declaredTools,
  apiBaseUrl,
  onClose,
  onRefresh,
  visible = true,
  sessionId,
  instanceId,
  displayModes,
  toolEvents,
}: PluginUiPageProps) {
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState('');
  const [bridgeError, setBridgeError] = useState('');
  const [frameHeight, setFrameHeight] = useState(PLUGIN_UI_DEFAULT_HEIGHT);
  const frameRef = useRef<HTMLIFrameElement>(null);
  const boundServers = useMemo(() => normalizeSurfaceServers(server), [server]);
  const declaredToolNames = useMemo(
    () => new Set((declaredTools ?? []).filter((name): name is string => typeof name === 'string' && name.length > 0)),
    [declaredTools],
  );
  const declaredToolNamesRef = useRef(declaredToolNames);
  const widgetStateKey = useMemo(
    () => pluginUiWidgetStateKey(plugin, surfaceId, boundServers, instanceId),
    [plugin, surfaceId, boundServers, instanceId],
  );
  const widgetStateKeyRef = useRef(widgetStateKey);
  const [widgetState, setWidgetState] = useState<unknown>(() => loadPluginUiWidgetState(widgetStateKey));
  const widgetStateRef = useRef(widgetState);
  const [displayMode, setDisplayMode] = useState<PluginUiDisplayMode>(() => loadPluginUiDisplayMode(widgetStateKey));
  const displayModeRef = useRef(displayMode);
  const displayModesRef = useRef<readonly PluginUiDisplayMode[]>(
    displayModes?.length ? displayModes : PLUGIN_UI_DISPLAY_MODES,
  );
  const seenRuntimeEventsRef = useRef<Set<string>>(new Set());
  const closingRef = useRef(false);
  const apiBaseUrlRef = useRef(apiBaseUrl);
  const logLevelRef = useRef<PluginUiLogLevel>('info');
  const [logLevel, setLogLevel] = useState<PluginUiLogLevel>('info');
  const [pageTools, setPageTools] = useState<Record<string, PluginUiRegisteredTool>>({});
  const [subscriptions, setSubscriptions] = useState<PluginUiResourceSubscription[]>([]);
  const subscriptionsRef = useRef(subscriptions);
  const seenResourceEventsRef = useRef<Set<string>>(new Set());
  const hostRequestsRef = useRef(new Map<string | number, {
    resolve: (value: unknown) => void;
    reject: (reason: Error) => void;
    timer: number;
  }>());
  const hostRequestSequenceRef = useRef(0);
  const [elicitation, setElicitation] = useState<{
    id: string | number;
    requestId: string;
    schema: PluginUiElicitSchema;
    frameWindow: Window;
  } | null>(null);
  const elicitationRef = useRef<typeof elicitation>(null);
  const elicitationBusyRef = useRef(false);
  const [elicitationValues, setElicitationValues] = useState<Record<string, unknown>>({});
  const [elicitationError, setElicitationError] = useState('');
  const [samplingApproval, setSamplingApproval] = useState<{
    id: string | number;
    server: string;
    tool: string;
    request: PluginUiSamplingRequest;
    frameWindow: Window;
  } | null>(null);
  const samplingApprovalRef = useRef<typeof samplingApproval>(null);
  const samplingBusyRef = useRef(false);
  const [samplingError, setSamplingError] = useState('');

  const refresh = useCallback(() => {
    setRevision((value) => value + 1);
    setNotice('');
    setBridgeError('');
    setFrameHeight(PLUGIN_UI_DEFAULT_HEIGHT);
    setElicitation(null);
    elicitationRef.current = null;
    setElicitationError('');
    setSamplingApproval(null);
    samplingApprovalRef.current = null;
    setSamplingError('');
    onRefresh?.();
  }, [onRefresh]);

  useEffect(() => {
    setFrameHeight(PLUGIN_UI_DEFAULT_HEIGHT);
  }, [html, surfaceId]);

  useEffect(() => { declaredToolNamesRef.current = declaredToolNames; }, [declaredToolNames]);
  useEffect(() => { widgetStateRef.current = widgetState; }, [widgetState]);
  useEffect(() => { subscriptionsRef.current = subscriptions; }, [subscriptions]);
  useEffect(() => { displayModeRef.current = displayMode; }, [displayMode]);
  useEffect(() => { apiBaseUrlRef.current = apiBaseUrl; }, [apiBaseUrl]);
  useEffect(() => {
    displayModesRef.current = displayModes?.length ? displayModes : PLUGIN_UI_DISPLAY_MODES;
  }, [displayModes]);
  useEffect(() => {
    widgetStateKeyRef.current = widgetStateKey;
    const stored = loadPluginUiWidgetState(widgetStateKey);
    widgetStateRef.current = stored;
    setWidgetState(stored);
    const storedMode = loadPluginUiDisplayMode(widgetStateKey);
    displayModeRef.current = storedMode;
    setDisplayMode(storedMode);
  }, [widgetStateKey]);

  const requestPage = useCallback((
    method: 'tools/list' | 'tools/call', params: Record<string, unknown>,
  ): Promise<unknown> => {
    const frameWindow = frameRef.current?.contentWindow;
    if (!frameWindow) return Promise.reject(new Error(t("插件页面尚未加载。")));
    hostRequestSequenceRef.current += 1;
    const id = `host:${hostRequestSequenceRef.current}`;
    return new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => {
        hostRequestsRef.current.delete(id);
        reject(new Error(t(`插件页面没有在 10 秒内响应 ${method}。`)));
      }, 10_000);
      hostRequestsRef.current.set(id, { resolve, reject, timer });
      frameWindow.postMessage({ jsonrpc: '2.0', id, method, params }, '*');
    });
  }, []);

  const registerPageTools = useCallback((entries: unknown[]) => {
    setPageTools((current) => {
      let changed = false;
      const next = { ...current };
      for (const entry of entries) {
        const tool = normalizePluginUiPageTool(entry);
        if (!tool) continue;
        const approved = current[tool.name]?.approved || declaredToolNamesRef.current.has(tool.name);
        const merged = { ...tool, approved };
        const existing = current[tool.name];
        if (existing && existing.approved === merged.approved
          && existing.description === merged.description && existing.title === merged.title
          && JSON.stringify(existing.inputSchema) === JSON.stringify(merged.inputSchema)) {
          continue;
        }
        next[tool.name] = merged;
        changed = true;
      }
      return changed ? next : current;
    });
  }, []);

  const sendHostNotification = useCallback((method: string, params: Record<string, unknown>) => {
    const frameWindow = frameRef.current?.contentWindow;
    frameWindow?.postMessage({ jsonrpc: '2.0', method, params }, '*');
  }, []);

  const applyDisplayMode = useCallback((mode: PluginUiDisplayMode, persist = true) => {
    displayModeRef.current = mode;
    setDisplayMode(mode);
    if (persist) savePluginUiDisplayMode(widgetStateKeyRef.current, mode);
  }, []);

  const releaseSubscriptions = useCallback((notifyServer = true) => {
    const active = subscriptionsRef.current;
    subscriptionsRef.current = [];
    setSubscriptions([]);
    if (!notifyServer || !apiBaseUrl) return;
    for (const item of active) {
      void postMcpAppSubscription(apiBaseUrl, item.server, item.uri, false).catch(() => undefined);
    }
  }, [apiBaseUrl]);

  const releaseWidgetSession = useCallback(() => {
    widgetStateRef.current = undefined;
    setWidgetState(undefined);
    clearPluginUiWidgetSession(widgetStateKeyRef.current);
  }, []);

  /** Host-to-app: ask the page to quiesce before the iframe is removed. */
  const requestPageTeardown = useCallback((frameWindow: Window, reason: string): Promise<void> => {
    hostRequestSequenceRef.current += 1;
    const id = `host:teardown:${hostRequestSequenceRef.current}`;
    return new Promise((resolve) => {
      const timer = window.setTimeout(() => {
        hostRequestsRef.current.delete(id);
        resolve();
      }, 1000);
      hostRequestsRef.current.set(id, { resolve: () => resolve(), reject: () => resolve(), timer });
      frameWindow.postMessage({
        jsonrpc: '2.0', id, method: 'ui/resource-teardown', params: { reason: reason.slice(0, 200) },
      }, '*');
    });
  }, []);

  const closePage = useCallback(async () => {
    if (closingRef.current) return;
    closingRef.current = true;
    const frameWindow = frameRef.current?.contentWindow;
    if (frameWindow) void requestPageTeardown(frameWindow, 'closed').catch(() => undefined);
    releaseSubscriptions();
    releaseWidgetSession();
    onClose?.();
  }, [onClose, releaseSubscriptions, releaseWidgetSession, requestPageTeardown]);

  // Lifecycle: a session-scoped page instance also tears down when its host
  // pane unmounts (conversation switch, tab close) without calling `onClose`.
  // The iframe leaves the DOM either way; this lets the page release server
  // resources/subscriptions first, bounded by the same 1s teardown timeout.
  useEffect(() => () => {
    const frameWindow = frameRef.current?.contentWindow;
    if (!frameWindow) return;
    void requestPageTeardown(frameWindow, 'unmounted').catch(() => undefined);
  }, [requestPageTeardown]);

  const decideSampling = useCallback(async (allow: boolean) => {
    const active = samplingApprovalRef.current;
    if (!active || samplingBusyRef.current) return;
    samplingBusyRef.current = true;
    setSamplingError('');
    const reply = (body: JsonRpcReply) => {
      if (frameRef.current?.contentWindow !== active.frameWindow) return;
      active.frameWindow.postMessage({ jsonrpc: '2.0', id: active.id, ...body }, '*');
    };
    const finish = () => {
      setSamplingApproval(null);
      samplingApprovalRef.current = null;
      samplingBusyRef.current = false;
    };
    if (!allow) {
      reply({ error: { code: -32000, message: t("用户拒绝了模型采样请求。") } });
      setNotice(t(`插件页面「${title}」的模型采样请求已被用户拒绝。`));
      finish();
      return;
    }
    if (!apiBaseUrl) {
      reply({ error: { code: -32000, message: t("插件页面没有绑定后端地址。") } });
      finish();
      return;
    }
    try {
      const result = await postMcpAppSampling(apiBaseUrl, active.server, active.request);
      reply({ result });
      setBridgeError('');
      setNotice(t(`插件页面「${title}」请求了模型采样（${active.server}，上限 ${active.request.maxTokens} tokens）。`));
    } catch (error) {
      const message = error instanceof Error ? error.message.slice(0, 300) : '模型采样失败。';
      setSamplingError(message);
      reply({ error: { code: -32000, message } });
    } finally {
      finish();
    }
  }, [apiBaseUrl, title]);

  const samplingPromptSummary = useCallback((request: PluginUiSamplingRequest): string => {
    const firstUser = request.messages.find((message) => message.role === 'user');
    const text = firstUser?.content ?? request.messages[0]?.content ?? '';
    return text.length > 160 ? `${text.slice(0, 160)}…` : text;
  }, []);

  const decideElicitation = useCallback(async (allow: boolean) => {
    const active = elicitationRef.current;
    if (!active || elicitationBusyRef.current) return;
    elicitationBusyRef.current = true;
    setElicitationError('');
    let content: Record<string, unknown> = {};
    if (allow) {
      try {
        content = validatePluginUiElicitContent(active.schema, elicitationValues);
      } catch (error) {
        elicitationBusyRef.current = false;
        setElicitationError(error instanceof Error ? error.message : String(error));
        return;
      }
    }
    const frameWindow = frameRef.current?.contentWindow === active.frameWindow ? active.frameWindow : null;
    const finish = (accepted: boolean, action: string) => {
      if (frameWindow) {
        frameWindow.postMessage({
          jsonrpc: '2.0',
          id: active.id,
          result: accepted ? { action: 'accept', content } : { action },
        }, '*');
      }
      setElicitation(null);
      elicitationRef.current = null;
      setElicitationValues({});
      setNotice(accepted
        ? t(`插件页面「${title}」的表单已由用户确认。`)
        : t(`插件页面「${title}」的表单已拒绝。`));
      setBridgeError(accepted ? '' : '用户拒绝了插件页面的表单请求。');
    };
    if (!apiBaseUrl) {
      finish(false, 'cancel');
      elicitationBusyRef.current = false;
      return;
    }
    try {
      const result = await api<{ allowed?: boolean }>(
        apiBaseUrl,
        `/api/approvals/${encodeURIComponent(active.requestId)}/decide`,
        { method: 'POST', json: { decision: allow ? 'allow_once' : 'deny' } },
      );
      const settledAllow = allow && result?.allowed === true;
      finish(settledAllow, settledAllow ? 'accept' : 'decline');
    } catch (error) {
      // Fail closed: if the approval channel cannot settle the ask, the page
      // never receives form content.
      finish(false, 'cancel');
      setBridgeError(`插件页面表单确认失败：${error instanceof Error ? error.message.slice(0, 300) : '未知错误'}`);
    } finally {
      elicitationBusyRef.current = false;
    }
  }, [apiBaseUrl, elicitationValues, title]);

  const invokePageTool = useCallback(async (tool: PluginUiRegisteredTool) => {
    if (!tool.approved) {
      setBridgeError(`页面工具 ${tool.name} 尚未获得宿主批准。`);
      return;
    }
    let args: Record<string, unknown> = {};
    const raw = window.prompt(`页面工具 ${tool.name} 的 JSON 参数`, '{}');
    if (raw === null) return;
    try {
      const parsed: unknown = JSON.parse(raw || '{}');
      if (!isRecord(parsed)) throw new Error(t("参数必须是 JSON 对象。"));
      args = parsed;
    } catch (error) {
      setBridgeError(`页面工具参数无效：${error instanceof Error ? error.message.slice(0, 300) : '未知错误'}`);
      return;
    }
    try {
      const result = await requestPage('tools/call', { name: tool.name, arguments: args });
      setBridgeError('');
      setNotice(t(`宿主调用了页面工具 ${tool.name}（${JSON.stringify(result).slice(0, 160)}）。`));
    } catch (error) {
      setBridgeError(`页面工具 ${tool.name} 调用失败：${error instanceof Error ? error.message.slice(0, 300) : '未知错误'}`);
    }
  }, [requestPage]);

  useEffect(() => {
    if (!apiBaseUrl || subscriptions.length === 0) return undefined;
    let stopped = false;
    const poll = async () => {
      try {
        const body = await api<{ events?: PluginUiResourceEvent[] }>(
          apiBaseUrl, '/api/mcp/manager/events?limit=50',
        );
        if (stopped) return;
        const updates = collectPluginUiResourceUpdates(
          Array.isArray(body.events) ? body.events : [],
          subscriptionsRef.current,
          seenResourceEventsRef.current,
        );
        const frameWindow = frameRef.current?.contentWindow;
        for (const update of updates) {
          frameWindow?.postMessage({
            jsonrpc: '2.0',
            method: 'notifications/resources/updated',
            params: { uri: update.uri, server: update.server },
          }, '*');
        }
      } catch {
        // Polling is best effort; a disconnected backend must not spam errors.
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), PLUGIN_UI_RESOURCE_POLL_MS);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [apiBaseUrl, subscriptions]);

  useEffect(() => () => {
    const frameWindow = frameRef.current?.contentWindow;
    if (frameWindow) {
      const id = `host:teardown:unmount`;
      frameWindow.postMessage({
        jsonrpc: '2.0', id, method: 'ui/resource-teardown', params: { reason: 'unmount' },
      }, '*');
    }
    for (const pending of hostRequestsRef.current.values()) {
      window.clearTimeout(pending.timer);
      pending.reject(new Error(t("插件页面已卸载。")));
    }
    hostRequestsRef.current.clear();
    const base = apiBaseUrlRef.current;
    for (const item of subscriptionsRef.current) {
      if (base) void postMcpAppSubscription(base, item.server, item.uri, false).catch(() => undefined);
    }
    subscriptionsRef.current = [];
    widgetStateRef.current = undefined;
  }, []);

  useEffect(() => {
    const handleMessage = (event: MessageEvent<unknown>) => {
      // The source check is the primary boundary: only the guest document this
      // component mounted may drive either bridge, regardless of origin spoofing.
      const frameWindow = frameRef.current?.contentWindow;
      if (!frameWindow || event.source !== frameWindow) return;

      if (isPluginUiJsonRpcMessage(event.data)) {
        // Responses to host-initiated page requests (`tools/list`/`tools/call`)
        // arrive before request parsing; they have an id but no method.
        const response = parsePluginUiJsonRpcResponse(event.data, event.origin);
        if (response) {
          const pending = hostRequestsRef.current.get(response.id);
          if (pending) {
            hostRequestsRef.current.delete(response.id);
            window.clearTimeout(pending.timer);
            if (response.error) pending.reject(new Error(response.error.message));
            else pending.resolve(response.result);
          }
          return;
        }
        const request = parsePluginUiJsonRpc(event.data, event.origin);
        if (!request) {
          if (event.origin === PLUGIN_UI_SANDBOX_ORIGIN) {
            setBridgeError('已忽略插件页面的无效 JSON-RPC 请求（来源或大小不符合白名单）。');
          }
          return;
        }
        handleJsonRpcRequest(request, frameWindow);
        return;
      }

      const request = parsePluginUiRequest(event.data, event.origin);
      if (!request) {
        const declared = isRecord(event.data) && typeof event.data.type === 'string' ? event.data.type : '';
        if (declared.startsWith('atlas:')) setBridgeError(`已忽略插件页面的无效请求（${declared}）。`);
        return;
      }
      const detail = { plugin, surface: surfaceId, title };
      if (request.type === 'atlas:message') {
        window.dispatchEvent(new CustomEvent(PLUGIN_UI_MESSAGE_EVENT, { detail: { ...detail, text: request.text } }));
        setBridgeError('');
        setNotice(t(`插件页面「${title}」发送了一条消息（已交给当前对话）。`));
        if (request.id !== undefined) frameWindow.postMessage({ type: 'atlas:message-result', id: request.id, ok: true }, '*');
        return;
      }
      if (request.type === 'atlas:update-context') {
        window.dispatchEvent(new CustomEvent(PLUGIN_UI_CONTEXT_EVENT, { detail: { ...detail, text: request.text } }));
        setBridgeError('');
        setNotice(t(`插件页面「${title}」更新了模型上下文（来源已记录）。`));
        if (request.id !== undefined) frameWindow.postMessage({ type: 'atlas:update-context-result', id: request.id, ok: true }, '*');
        return;
      }
      // call-tool: the request is answered inside the page's own window. The
      // reply's target origin must be `*` because an opaque sandbox has no
      // usable origin string; the source check still bounds who gets it.
      void (async () => {
        try {
          if (!apiBaseUrl || !plugin) throw new Error(t("插件页面没有绑定插件信息，无法调用工具。"));
          const { server: target, result } = await callBoundTool(apiBaseUrl, plugin, request.name, request.args);
          if (frameRef.current?.contentWindow !== frameWindow) return;
          setBridgeError('');
          setNotice(t(`插件页面「${title}」调用了工具 ${request.name}（${target}）。`));
          frameWindow.postMessage({
            type: 'atlas:call-tool-result',
            ...(request.id === undefined ? {} : { id: request.id }),
            ok: true,
            result,
          }, '*');
        } catch (error) {
          if (frameRef.current?.contentWindow !== frameWindow) return;
          const message = error instanceof Error ? error.message : String(error);
          setNotice('');
          setBridgeError(`工具 ${request.name} 调用失败：${message.slice(0, 300)}`);
          frameWindow.postMessage({
            type: 'atlas:call-tool-result',
            ...(request.id === undefined ? {} : { id: request.id }),
            ok: false,
            error: message.slice(0, 300),
          }, '*');
        }
      })();
    };

    function handleJsonRpcRequest(request: PluginUiJsonRpcRequest, frameWindow: Window): void {
      const alive = () => frameRef.current?.contentWindow === frameWindow;
      const reply = (body: JsonRpcReply): void => {
        if (!alive() || request.id === undefined) return;
        frameWindow.postMessage({ jsonrpc: '2.0', id: request.id, ...body }, '*');
      };
      const fail = (error: unknown): void => {
        if (!alive()) return;
        const rpc = error instanceof PluginUiRpcError
          ? error
          : new PluginUiRpcError(-32000, error instanceof Error ? error.message : String(error));
        const message = rpc.message.slice(0, 300);
        setNotice('');
        setBridgeError(`${request.method} 失败：${message}`);
        reply({ error: { code: rpc.code, message } });
      };

      if (request.method === 'ui/initialize') {
        const requestedVersion = typeof request.params.protocolVersion === 'string'
          && request.params.protocolVersion.length > 0
          && request.params.protocolVersion.length <= 64
          ? request.params.protocolVersion
          : MCP_APPS_PROTOCOL_VERSION;
        setBridgeError('');
        reply({
          result: {
            protocolVersion: requestedVersion,
            hostInfo: PLUGIN_UI_HOST_INFO,
            hostCapabilities: pluginUiHostCapabilities(surfaceId, undefined, instanceId),
            hostContext: {
              ...mcpAppHostContext(displayModeRef.current, displayModesRef.current, widgetStateRef.current),
              ...(plugin ? { plugin } : {}),
              ...(surfaceId ? { surfaceId } : {}),
              ...(instanceId ? { instanceId } : {}),
              title,
              servers: boundServers,
              visible,
              ...(widgetStateRef.current === undefined ? {} : { widgetState: widgetStateRef.current }),
            },
            ...(widgetStateRef.current === undefined ? {} : { widgetState: widgetStateRef.current }),
          },
        });
        return;
      }

      if (request.method === 'ui/size-changed') {
        const height = clampHeight(request.params.height);
        if (height !== null) setFrameHeight(height);
        reply({ result: {} });
        return;
      }

      if (request.method === 'ui/request-display-mode') {
        const requested = parseMcpAppDisplayMode(request.params.mode);
        const current = displayModeRef.current;
        if (!requested || !displayModesRef.current.includes(requested)) {
          // Decline by reporting the mode actually in effect.
          setNotice(t(`插件页面「${title}」请求的显示模式不受支持。`));
          reply({ result: { mode: current } });
          return;
        }
        applyDisplayMode(requested);
        setBridgeError('');
        setNotice(t(`插件页面「${title}」切换到 ${requested} 显示模式。`));
        reply({ result: { mode: requested } });
        return;
      }

      if (request.method === 'ui/resource-teardown') {
        const reason = typeof request.params.reason === 'string'
          ? request.params.reason.slice(0, 200) : 'page-requested';
        releaseSubscriptions();
        releaseWidgetSession();
        setBridgeError('');
        setNotice(t(`插件页面「${title}」已释放资源（${reason}）。`));
        reply({ result: {} });
        return;
      }

      // MCP Apps notifications never get a reply.
      if (request.id === undefined && request.method.endsWith('/initialized')) {
        sendHostNotification('ui/notifications/host-context-changed', {
          ...(plugin ? { plugin } : {}),
          ...(surfaceId ? { surfaceId } : {}),
          ...(instanceId ? { instanceId } : {}),
          title,
          servers: boundServers,
          visible,
          ...(widgetStateRef.current === undefined ? {} : { widgetState: widgetStateRef.current }),
        });
        void requestPage('tools/list', {}).then((result) => {
          if (isRecord(result) && Array.isArray(result.tools)) registerPageTools(result.tools);
        }).catch(() => undefined);
        return;
      }

      if (request.id === undefined && request.method === 'notifications/message') {
        try {
          const record = parsePluginUiLogParams(request.params);
          if (!pluginUiLogLevelVisible(record.level, logLevelRef.current)) return;
          const target = boundServers[0] ?? 'mcp-app';
          if (apiBaseUrl) void postMcpAppLog(apiBaseUrl, target, record).catch(() => undefined);
        } catch {
          // A malformed log notification is dropped; notifications cannot reply.
        }
        return;
      }

      if (request.id === undefined && request.method === 'ui/register-tool') {
        registerPageTools([request.params]);
        return;
      }

      if (request.method === 'ui/register-tool') {
        const tool = normalizePluginUiPageTool(request.params);
        if (!tool) {
          fail(new PluginUiRpcError(-32602, t("ui/register-tool 需要有效的工具描述。")));
          return;
        }
        registerPageTools([request.params]);
        reply({ result: {
          registered: true,
          approved: declaredToolNamesRef.current.has(tool.name),
          requiresApproval: !declaredToolNamesRef.current.has(tool.name),
        } });
        return;
      }

      if (request.method === 'logging/setLevel') {
        const level = typeof request.params.level === 'string'
          ? request.params.level.toLowerCase() : '';
        if (!(PLUGIN_UI_LOG_LEVELS as readonly string[]).includes(level)) {
          fail(new PluginUiRpcError(-32602, t(`logging/setLevel 需要有效级别（${PLUGIN_UI_LOG_LEVELS.join('、')}）。`)));
          return;
        }
        logLevelRef.current = level as PluginUiLogLevel;
        setLogLevel(level as PluginUiLogLevel);
        setBridgeError('');
        setNotice(t(`插件页面「${title}」将日志级别设为 ${level}。`));
        reply({ result: {} });
        return;
      }

      if (request.method === 'ui/get-widget-state') {
        reply({ result: { widgetState: widgetStateRef.current ?? {} } });
        return;
      }

      if (request.method === 'ui/set-widget-state') {
        try {
          const state = request.params.widgetState ?? request.params.state;
          if (state === undefined) throw new PluginUiRpcError(-32602, t("ui/set-widget-state 需要 widgetState。"));
          let serialized: string;
          try {
            serialized = JSON.stringify(state);
          } catch {
            throw new PluginUiRpcError(-32602, t("widgetState 必须可序列化为 JSON。"));
          }
          if (utf8Bytes(serialized) > PLUGIN_UI_MAX_WIDGET_STATE_BYTES) {
            throw new PluginUiRpcError(-32602, t(`widgetState 超过 ${PLUGIN_UI_MAX_WIDGET_STATE_BYTES} 字节上限。`));
          }
          const stored: unknown = JSON.parse(serialized);
          widgetStateRef.current = stored;
          setWidgetState(stored);
          savePluginUiWidgetState(widgetStateKeyRef.current, stored);
          setBridgeError('');
          reply({ result: { widgetState: stored } });
        } catch (error) {
          fail(error);
        }
        return;
      }

      if (request.method === 'ui/message' || request.method === 'ui/update-model-context') {
        const text = pluginUiContentText(request.params.content ?? request.params.text);
        if (!text) {
          fail(new PluginUiRpcError(-32602, t(`${request.method} 需要非空文本内容。`)));
          return;
        }
        const detail = { plugin, surface: surfaceId, title };
        if (request.method === 'ui/message') {
          window.dispatchEvent(new CustomEvent(PLUGIN_UI_MESSAGE_EVENT, {
            detail: { ...detail, text, content: request.params.content },
          }));
          setBridgeError('');
          setNotice(t(`插件页面「${title}」发送了一条消息（已交给当前对话）。`));
        } else {
          window.dispatchEvent(new CustomEvent(PLUGIN_UI_CONTEXT_EVENT, {
            detail: { ...detail, text, content: request.params.content },
          }));
          setBridgeError('');
          setNotice(t(`插件页面「${title}」更新了模型上下文（来源已记录）。`));
        }
        reply({ result: {} });
        return;
      }

      if (request.method === 'ui/open-link') {
        try {
          const target = pluginUiOpenLinkTarget(request.params);
          const opened = window.open(target, '_blank', 'noopener');
          setBridgeError('');
          setNotice(t(`插件页面「${title}」请求打开外部链接（已交给系统浏览器）。`));
          reply({ result: { opened: Boolean(opened) } });
        } catch (error) {
          fail(error);
        }
        return;
      }

      if (request.method === 'ui/download-file') {
        try {
          const download = parsePluginUiDownload(request.params);
          triggerDownload(download);
          setBridgeError('');
          setNotice(t(`插件页面「${title}」下载了 ${download.filename}（${download.bytes} 字节）。`));
          reply({ result: { filename: download.filename, bytes: download.bytes, mimeType: download.mimeType } });
        } catch (error) {
          fail(error);
        }
        return;
      }

      if (request.method === 'tools/list') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const tools = await listServerTools(apiBaseUrl, target);
            if (!alive()) return;
            setBridgeError('');
            setNotice(t(`插件页面「${title}」读取了 ${target} 的工具列表（${tools.length} 个）。`));
            reply({ result: { tools } });
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'tools/call') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const rawName = typeof request.params.name === 'string' ? request.params.name.trim() : '';
            if (!rawName || rawName.length > 256) {
              throw new PluginUiRpcError(-32602, t("tools/call 需要有效的工具名称。"));
            }
            // Multi-bound pages may select the server with an explicit
            // `server`/`server_name`, or by passing the `server__tool`
            // qualified name the host uses internally.
            const prefixedServer = boundServers.find((name) => rawName.startsWith(`${name}__`)) ?? '';
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name ?? prefixedServer,
            );
            if (prefixedServer && prefixedServer !== target) {
              throw new PluginUiRpcError(
                -32602,
                t(`工具 ${rawName} 属于 ${prefixedServer}，与请求的 server ${target} 不一致。`),
              );
            }
            const name = bareToolName(rawName, target);
            const args = isRecord(request.params.arguments) ? request.params.arguments : {};
            frameWindow.postMessage({
              jsonrpc: '2.0',
              method: 'ui/notifications/tool-input',
              params: { toolInfo: { tool: { name } }, arguments: args },
            }, '*');
            const { result } = await postMcpAppTool(apiBaseUrl, target, name, args);
            if (!alive()) return;
            if (isMcpAppToolCancelledResult(result)) {
              frameWindow.postMessage({
                jsonrpc: '2.0',
                method: 'ui/notifications/tool-cancelled',
                params: { reason: isRecord(result) && typeof result.reason === 'string' ? result.reason : 'cancelled' },
              }, '*');
            } else {
              frameWindow.postMessage({
                jsonrpc: '2.0',
                method: 'ui/notifications/tool-result',
                params: isRecord(result) ? result : { content: [] },
              }, '*');
            }
            setBridgeError('');
            setNotice(t(`插件页面「${title}」调用了工具 ${name}（${target}）。`));
            reply({ result: result ?? null });
          } catch (error) {
            if (alive()) {
              const message = error instanceof Error ? error.message : String(error);
              const reason = mcpAppCancellationReason(error);
              frameWindow.postMessage({
                jsonrpc: '2.0',
                method: reason === null ? 'ui/notifications/tool-result' : 'ui/notifications/tool-cancelled',
                params: reason === null
                  ? { content: [{ type: 'text', text: message.slice(0, 300) }], isError: true }
                  : { reason },
              }, '*');
            }
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'resources/list' || request.method === 'resources/templates/list') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const cursor = typeof request.params.cursor === 'string' ? request.params.cursor : undefined;
            const result = request.method === 'resources/list'
              ? await listMcpResources(apiBaseUrl, target, cursor)
              : await listMcpResourceTemplates(apiBaseUrl, target, cursor);
            if (!alive()) return;
            setBridgeError('');
            reply({ result });
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'resources/read') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const uri = typeof request.params.uri === 'string' ? request.params.uri.trim() : '';
            if (!uri || utf8Bytes(uri) > 4096) {
              throw new PluginUiRpcError(-32602, t("resources/read 需要有效的资源 URI。"));
            }
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const contents = await readMcpResource(apiBaseUrl, target, uri);
            if (!alive()) return;
            setBridgeError('');
            setNotice(t(`插件页面「${title}」读取了资源 ${uri}（${target}）。`));
            reply({ result: { contents } });
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'resources/subscribe' || request.method === 'resources/unsubscribe') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const uri = typeof request.params.uri === 'string' ? request.params.uri.trim() : '';
            if (!uri || utf8Bytes(uri) > 4096) {
              throw new PluginUiRpcError(-32602, t(`${request.method} 需要有效的资源 URI。`));
            }
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const subscribe = request.method === 'resources/subscribe';
            await postMcpAppSubscription(apiBaseUrl, target, uri, subscribe);
            if (!alive()) return;
            setSubscriptions((current) => {
              const without = current.filter((item) => !(item.server === target && item.uri === uri));
              return subscribe ? [...without, { server: target, uri }] : without;
            });
            setBridgeError('');
            setNotice(subscribe
              ? t(`插件页面「${title}」订阅了资源 ${uri}（${target}）。`)
              : t(`插件页面「${title}」取消了资源订阅 ${uri}（${target}）。`));
            reply({ result: subscribe ? { subscribed: true } : { unsubscribed: true } });
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'sampling/createMessage') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const sampling = parsePluginUiSamplingParams(request.params);
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const toolRaw = request.params.tool ?? request.params.toolName ?? request.params.tool_name;
            const tool = typeof toolRaw === 'string' && toolRaw.trim()
              ? toolRaw.trim().slice(0, 256) : 'sampling/createMessage';
            if (request.id === undefined) {
              throw new PluginUiRpcError(-32600, t("sampling/createMessage 需要请求 id。"));
            }
            setBridgeError('');
            setSamplingError('');
            setNotice(t(`插件页面「${title}」请求模型采样，等待用户确认。`));
            const active = {
              id: request.id,
              server: target,
              tool,
              request: sampling,
              frameWindow,
            };
            samplingApprovalRef.current = active;
            setSamplingApproval(active);
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.method === 'elicitation/create') {
        void (async () => {
          try {
            if (!apiBaseUrl) throw new PluginUiRpcError(-32000, t("插件页面没有绑定后端地址。"));
            const schema = parsePluginUiElicitParams(request.params);
            const target = resolvePluginSurfaceServer(
              boundServers,
              request.params.server ?? request.params.server_name,
            );
            const created = await postMcpAppElicit(apiBaseUrl, target, schema);
            if (!alive()) return;
            if (created.action !== 'pending' || !created.request_id) {
              setBridgeError('用户或策略拒绝了插件页面的表单请求。');
              reply({ result: { action: 'decline' } });
              return;
            }
            setBridgeError('');
            setElicitationError('');
            setElicitationValues({});
            setNotice(t(`插件页面「${title}」请求填写表单，等待用户确认。`));
            const active = {
              id: request.id as string | number,
              requestId: created.request_id,
              schema,
              frameWindow,
            };
            elicitationRef.current = active;
            setElicitation(active);
          } catch (error) {
            fail(error);
          }
        })();
        return;
      }

      if (request.id !== undefined) {
        reply({ error: { code: -32601, message: t(`未知方法：${request.method}`) } });
      }
    }

    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [
    apiBaseUrl, applyDisplayMode, boundServers, plugin, registerPageTools, releaseSubscriptions,
    releaseWidgetSession, requestPage, sendHostNotification, surfaceId, title, visible,
  ]);

  const toolAssociation = useMemo(
    () => ({ sessionId, plugin, servers: boundServers }),
    [boundServers, plugin, sessionId],
  );
  const lastPartialCharsRef = useRef<Map<string, number>>(new Map());
  const completedToolsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    const frameWindow = frameRef.current?.contentWindow;
    if (!frameWindow) return;
    for (const event of toolEvents ?? []) {
      if (!mcpAppToolEventMatches(event, toolAssociation)) continue;
      if (event.type === 'preparing') {
        const key = event.toolCallId || event.name || '';
        if (key && completedToolsRef.current.has(key)) continue;
        const last = key ? lastPartialCharsRef.current.get(key) : undefined;
        if (key && last !== undefined && typeof event.chars === 'number' && event.chars <= last) continue;
        if (key && typeof event.chars === 'number') lastPartialCharsRef.current.set(key, event.chars);
        frameWindow.postMessage({
          jsonrpc: '2.0',
          method: 'ui/notifications/tool-input-partial',
          params: {
            ...(event.name ? { toolInfo: { tool: { name: event.name } } } : {}),
            arguments: event.arguments ?? recoverMcpAppPartialArguments(event.preview),
            ...(event.chars === undefined ? {} : { chars: event.chars }),
          },
        }, '*');
      } else {
        frameWindow.postMessage({
          jsonrpc: '2.0',
          method: 'ui/notifications/tool-cancelled',
          params: { reason: event.reason ?? 'cancelled' },
        }, '*');
      }
    }
  }, [toolAssociation, toolEvents]);

  useEffect(() => {
    if (!sessionId && !plugin && !boundServers.length) return undefined;
    const deliver = (state: {
      runs?: Array<{ conversationId?: string; events?: Array<{ id?: string; type?: string; data?: Record<string, unknown> }> }>;
    }) => {
      const frameWindow = frameRef.current?.contentWindow;
      if (!frameWindow) return;
      for (const run of state.runs ?? []) {
        for (const event of run.events ?? []) {
          const eventId = typeof event.id === 'string' ? event.id : '';
          if (eventId) {
            if (seenRuntimeEventsRef.current.has(eventId)) continue;
            seenRuntimeEventsRef.current.add(eventId);
          }
          const data = event.data ?? {};
          if (event.type === 'tool.completed') {
            const key = String(data.tool_call_id ?? data.name ?? '');
            if (key) completedToolsRef.current.add(key);
          }
          const mapped = mcpAppToolEventFromRuntime(
            { type: String(event.type ?? ''), data }, String(run.conversationId ?? ''),
          );
          if (!mapped || !mcpAppToolEventMatches(mapped, toolAssociation)) continue;
          if (mapped.type === 'preparing') {
            const key = mapped.toolCallId || mapped.name || '';
            if (key && completedToolsRef.current.has(key)) continue;
            const last = key ? lastPartialCharsRef.current.get(key) : undefined;
            if (key && last !== undefined && typeof mapped.chars === 'number' && mapped.chars <= last) continue;
            if (key && typeof mapped.chars === 'number') lastPartialCharsRef.current.set(key, mapped.chars);
            frameWindow.postMessage({
              jsonrpc: '2.0',
              method: 'ui/notifications/tool-input-partial',
              params: {
                ...(mapped.name ? { toolInfo: { tool: { name: mapped.name } } } : {}),
                arguments: mapped.arguments ?? {},
                ...(mapped.chars === undefined ? {} : { chars: mapped.chars }),
              },
            }, '*');
          } else {
            frameWindow.postMessage({
              jsonrpc: '2.0',
              method: 'ui/notifications/tool-cancelled',
              params: { reason: mapped.reason ?? 'cancelled' },
            }, '*');
          }
        }
      }
    };
    deliver(useAtlasStore.getState());
    return useAtlasStore.subscribe(deliver);
  }, [boundServers, plugin, sessionId, toolAssociation]);

  const displayModeIsFullscreen = displayMode === 'fullscreen';
  const displayModeIsSide = displayMode === 'side';

  return (
    <section
      hidden={!visible && !displayModeIsFullscreen}
      data-display-mode={displayMode}
      data-instance-id={instanceId || undefined}
      className={displayModeIsFullscreen
        ? 'fixed inset-0 z-[100] grid grid-rows-[auto_minmax(0,1fr)] gap-2 bg-canvas p-3 shadow-2xl'
        : 'grid gap-2 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]'}
      aria-label={t(`${title} 插件页面`)}
    >
      <header className="flex flex-wrap items-center justify-between gap-2">
        <strong className="truncate text-[12px]">{title}</strong>
        <span className="rounded bg-sunken px-2 py-1 text-[10px] text-fg-3">{t(`受控桥接`)}</span>
        <button type="button" className="rounded px-2 py-1 text-xs" aria-label={t("刷新插件页面")} onClick={refresh}>
          {t("刷新")}
        </button>
        <button
          type="button"
          className="rounded px-2 py-1 text-xs"
          aria-label={t("关闭插件页面")}
          onClick={() => { void closePage(); }}
          disabled={!onClose}
        >
          {t("关闭")}
        </button>
      </header>
      <iframe
        ref={frameRef}
        key={revision}
        title={title}
        srcDoc={constrainPluginHtml(html)}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        style={{ height: displayModeIsFullscreen ? '100%' : displayModeIsSide ? Math.max(frameHeight, PLUGIN_UI_SIDE_HEIGHT) : frameHeight }}
        className="min-h-[180px] w-full rounded-lg border-0 bg-white"
      />
      {samplingApproval ? <section className="grid gap-2" aria-label={t("插件页面模型采样请求")}>
        <ApprovalCard
          requestKey={`sampling:${samplingApproval.server}:${String(samplingApproval.id)}`}
          title={t(`插件页面「${title}」请求使用模型`) }
          description={t(`服务 ${samplingApproval.server} 的 ${samplingApproval.tool} 请求采样；允许后才会调用模型。`)}
          detail={<div className="grid gap-1" aria-label={t("采样请求摘要")}>
            <span>{t(`服务：${samplingApproval.server}`)}</span>
            <span>{t(`工具：${samplingApproval.tool}`)}</span>
            <span>{t(`提示：${samplingPromptSummary(samplingApproval.request)}`)}</span>
            <span>{t(`上限：${samplingApproval.request.maxTokens} tokens`)}</span>
          </div>}
          allowLabel={t("允许采样")}
          rejectLabel={t("拒绝")}
          onAllow={() => void decideSampling(true)}
          onReject={() => void decideSampling(false)}
        />
        {samplingError ? <p role="alert" className="m-0 text-[10.5px] text-danger">{samplingError}</p> : null}
      </section> : null}
      {elicitation ? <section className="grid gap-2" aria-label={t("插件页面表单请求")}>
        <ApprovalCard
          requestKey={elicitation.requestId}
          title={elicitation.schema.title || '插件页面请求填写信息'}
          description={elicitation.schema.message}
          detail={<div className="grid gap-2" aria-label={t("插件页面表单字段")}>
            {elicitation.schema.fields.map((field) => <ElicitFieldInput
              key={field.name}
              field={field}
              value={elicitationValues[field.name]}
              onChange={(value) => setElicitationValues((current) => ({ ...current, [field.name]: value }))}
            />)}
            {!elicitation.schema.fields.length ? <span>{t(`此表单没有字段。`)}</span> : null}
          </div>}
          allowLabel={t("允许并提交")}
          rejectLabel={t("拒绝")}
          onAllow={() => void decideElicitation(true)}
          onReject={() => void decideElicitation(false)}
        />
        {elicitationError ? <p role="alert" className="m-0 text-[10.5px] text-danger">{elicitationError}</p> : null}
      </section> : null}
      {Object.keys(pageTools).length > 0 ? <fieldset className="grid gap-1 rounded-lg bg-sunken px-2.5 py-2 text-[10.5px] text-fg-3" aria-label={t("页面注册工具")}>
        <legend className="px-1">{t(`页面注册工具（默认不可见，需宿主批准）`)}</legend>
        {Object.values(pageTools).map((tool) => <div key={tool.name} className="flex flex-wrap items-center gap-2">
          <label className="inline-flex items-center gap-1.5">
            <input type="checkbox" aria-label={t(`批准页面工具 ${tool.name}`)} checked={tool.approved}
              onChange={(event) => {
                const approved = event.currentTarget.checked;
                setPageTools((current) => current[tool.name]
                  ? { ...current, [tool.name]: { ...current[tool.name], approved } }
                  : current);
              }} />
            <span className="font-mono text-fg-2">{tool.name}</span>
            {tool.description ? <span className="text-fg-3">{tool.description.slice(0, 80)}</span> : null}
          </label>
          <button type="button" className="rounded px-1.5 py-0.5 text-[10px]"
            aria-label={t(`调用页面工具 ${tool.name}`)} disabled={!tool.approved}
            onClick={() => void invokePageTool(tool)}>{t("调用")}</button>
        </div>)}
      </fieldset> : null}
      {notice ? <p role="status" className="m-0 text-[10.5px] text-fg-3">{t(`${notice} 来源：插件页面「${title}」。`)}</p> : null}
      {bridgeError ? <p role="alert" className="m-0 text-[10.5px] text-danger">{bridgeError}</p> : null}
      <p className="m-0 text-[10px] text-fg-3">{t(`
 插件页面在隔离沙箱中运行（CSP 禁网），只能发送白名单请求：MCP Apps JSON-RPC（initialize、工具、
 资源、采样、表单、日志、订阅、打开链接、下载、调整高度、页面工具、widgetState）或 Atlas 消息、
 模型上下文、工具调用。宿主校验来源（仅此 iframe）与 32 KiB 上限；工具、资源、采样与日志均经
 宿主端点代理，采样受 token/超时/服务器白名单限制，表单必须由用户确认。当前日志级别：${logLevel}。
 `)}</p>
    </section>
  );
}

export default PluginUiPage;