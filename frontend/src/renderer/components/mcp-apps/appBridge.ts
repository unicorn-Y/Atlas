export type McpAppMethod =
  | 'ui/initialize'
  | 'tools/call'
  | 'resources/read'
  | 'ui/update-model-context'
  | 'ui/message'
  | 'ui/download-file';

export type McpAppPermissions = Partial<Record<McpAppMethod, boolean>>;

export type McpAppRequest = {
  jsonrpc: '2.0';
  id: string | number;
  method: McpAppMethod;
  params?: Record<string, unknown>;
};

export type McpAppReply = { result?: unknown; error?: { code: number; message: string } };
export type McpAppDispatch = (method: McpAppMethod, params: Record<string, unknown>) => Promise<unknown>;

const METHODS = new Set<McpAppMethod>([
  'ui/initialize', 'tools/call', 'resources/read', 'ui/update-model-context', 'ui/message', 'ui/download-file',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

/** Handles only JSON-RPC messages from the mounted app iframe and applies explicit grants. */
export class AppBridge {
  private readonly pending = new Map<string | number, number>();
  private disposed = false;

  constructor(
    private readonly frame: () => HTMLIFrameElement | null,
    private readonly dispatch: McpAppDispatch,
    private readonly permissions: McpAppPermissions,
    private readonly timeoutMs = 10_000,
    private readonly onBusyChange?: (busy: boolean) => void,
  ) {}

  async receive(event: MessageEvent<unknown>): Promise<boolean> {
    const frame = this.frame();
    if (this.disposed || !frame?.contentWindow || event.source !== frame.contentWindow) return false;
    const data = event.data;
    if (!isRecord(data) || data.jsonrpc !== '2.0' || !('id' in data)
      || typeof data.method !== 'string' || !METHODS.has(data.method as McpAppMethod)) return false;
    const { id, method } = data as unknown as McpAppRequest;
    if ((typeof id !== 'string' && typeof id !== 'number') || String(id).length > 128) return false;
    const appMethod = method as McpAppMethod;
    if (appMethod === 'ui/initialize') {
      const requestedVersion = isRecord(data.params) && typeof data.params.protocolVersion === 'string'
        ? data.params.protocolVersion : '2025-11-25';
      this.reply(id, { result: {
        protocolVersion: requestedVersion,
        hostInfo: { name: 'Atlas', version: '1' },
        hostCapabilities: { tools: {}, resources: {}, logging: {}, openLinks: {}, updateModelContext: {}, message: {}, downloadFile: {} },
      } });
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
      const result = await this.dispatch(appMethod, isRecord(data.params) ? data.params : {});
      if (!this.disposed && this.pending.has(id)) this.reply(id, { result });
    } catch (error) {
      if (!this.disposed && this.pending.has(id)) this.reply(id, {
        error: { code: -32000, message: error instanceof Error ? error.message.slice(0, 300) : 'Host request failed.' },
      });
    } finally {
      const pendingTimer = this.pending.get(id);
      if (pendingTimer != null) window.clearTimeout(pendingTimer);
      this.pending.delete(id);
      if (!this.pending.size) this.onBusyChange?.(false);
    }
    return true;
  }

  notify(method: string, params: Record<string, unknown>): void {
    this.frame()?.contentWindow?.postMessage({ jsonrpc: '2.0', method, params }, '*');
  }

  dispose(): void {
    this.disposed = true;
    const wasBusy = this.pending.size > 0;
    for (const timer of this.pending.values()) window.clearTimeout(timer);
    this.pending.clear();
    if (wasBusy) this.onBusyChange?.(false);
  }

  private reply(id: string | number, reply: McpAppReply): void {
    this.frame()?.contentWindow?.postMessage({ jsonrpc: '2.0', id, ...reply }, '*');
  }
}
