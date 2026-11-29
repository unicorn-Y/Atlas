import type {
  JsonRpcErrorObject, JsonRpcFailure, JsonRpcId, JsonRpcMessage, JsonRpcNotification,
  JsonRpcRequest, JsonRpcSuccess,
} from './protocol.js';
import type { JsonRpcTransport } from './transport.js';

export class JsonRpcProtocolError extends Error {
  readonly code: number;
  readonly data: unknown;

  constructor(error: JsonRpcErrorObject) {
    super(error.message);
    this.name = 'JsonRpcProtocolError';
    this.code = error.code;
    this.data = error.data;
  }
}

export class JsonRpcTransportClosedError extends Error {
  constructor(message = 'transport closed') {
    super(message);
    this.name = 'JsonRpcTransportClosedError';
  }
}

interface PendingRequest {
  resolve: (value: unknown) => void;
  reject: (error: Error) => void;
  timer: ReturnType<typeof setTimeout> | null;
}

type NotificationHandler = (params: unknown) => void;

/** Newline/object JSON-RPC 2.0 client: requests, notifications, and errors. */
export class JsonRpcConnection {
  private readonly transport: JsonRpcTransport;
  private readonly pending = new Map<JsonRpcId, PendingRequest>();
  private readonly handlers = new Map<string, Set<NotificationHandler>>();
  private readonly disposers: Array<() => void> = [];
  private nextId = 1;
  private closed = false;

  constructor(transport: JsonRpcTransport) {
    this.transport = transport;
    this.disposers.push(transport.onMessage((message) => this.handle(message)));
    if (transport.onClose) {
      this.disposers.push(transport.onClose((error) => this.close(error)));
    }
  }

  request<R = unknown>(method: string, params?: unknown, timeoutMs = 120_000): Promise<R> {
    if (this.closed) return Promise.reject(new JsonRpcTransportClosedError());
    const id = this.nextId++;
    const message: JsonRpcRequest = { jsonrpc: '2.0', id, method };
    if (params !== undefined) message.params = params;
    return new Promise<R>((resolve, reject) => {
      const timer = timeoutMs > 0 ? setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`JSON-RPC request timed out: ${method}`));
      }, timeoutMs) : null;
      this.pending.set(id, {
        resolve: (value) => resolve(value as R),
        reject,
        timer,
      });
      Promise.resolve(this.transport.send(message)).catch((error: unknown) => {
        this.pending.delete(id);
        if (timer) clearTimeout(timer);
        reject(error instanceof Error ? error : new Error(String(error)));
      });
    });
  }

  notify(method: string, params?: unknown): void {
    if (this.closed) throw new JsonRpcTransportClosedError();
    const message: JsonRpcNotification = { jsonrpc: '2.0', method };
    if (params !== undefined) message.params = params;
    void Promise.resolve(this.transport.send(message)).catch(() => undefined);
  }

  onNotification(method: string, handler: NotificationHandler): () => void {
    let set = this.handlers.get(method);
    if (!set) {
      set = new Set();
      this.handlers.set(method, set);
    }
    set.add(handler);
    return () => { set?.delete(handler); };
  }

  close(error?: Error): void {
    if (this.closed) return;
    this.closed = true;
    for (const disposer of this.disposers.splice(0)) {
      try { disposer(); } catch { /* best effort */ }
    }
    const failure = error ?? new JsonRpcTransportClosedError();
    for (const [id, pending] of this.pending) {
      this.pending.delete(id);
      if (pending.timer) clearTimeout(pending.timer);
      pending.reject(failure);
    }
  }

  dispose(): void {
    this.close();
    this.transport.close?.();
  }

  private handle(input: JsonRpcMessage | string): void {
    if (this.closed) return;
    let message: JsonRpcMessage;
    try {
      message = typeof input === 'string' ? JSON.parse(input) as JsonRpcMessage : input;
    } catch {
      return;
    }
    if (!message || typeof message !== 'object') return;
    if ('id' in message && (message as JsonRpcSuccess | JsonRpcFailure).id !== undefined) {
      const response = message as JsonRpcSuccess | JsonRpcFailure;
      if (response.id === null) return;
      const pending = this.pending.get(response.id);
      if (!pending) return;
      this.pending.delete(response.id);
      if (pending.timer) clearTimeout(pending.timer);
      if ('error' in response && response.error) {
        pending.reject(new JsonRpcProtocolError(response.error));
      } else {
        pending.resolve((response as JsonRpcSuccess).result);
      }
      return;
    }
    const notification = message as JsonRpcNotification;
    if (typeof notification.method !== 'string') return;
    for (const handler of this.handlers.get(notification.method) ?? []) {
      try { handler(notification.params); } catch { /* a listener never breaks the client */ }
    }
  }
}