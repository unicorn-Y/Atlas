import type {
  ConversationSummary, ModelSummary, RuntimeClientFrame, RuntimeServerFrame,
} from './protocol.js';

export interface AtlasHttpOptions {
  baseUrl: string;
  fetchImpl?: typeof fetch;
  headers?: Record<string, string>;
}

export interface RunEventPage {
  events: Array<Record<string, unknown>>;
  next_cursor: number;
  cursor: number;
  header?: Array<Record<string, unknown>>;
  tail?: Array<Record<string, unknown>>;
  has_more?: boolean;
}

export class AtlasHttpError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(status: number, body: unknown, message?: string) {
    super(message ?? `Atlas request failed with HTTP ${status}`);
    this.name = 'AtlasHttpError';
    this.status = status;
    this.body = body;
  }
}

/** REST surface needed by a client that drives the runtime WebSocket. */
export class AtlasHttpClient {
  readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly headers: Record<string, string>;

  constructor(options: AtlasHttpOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, '');
    const injected = options.fetchImpl;
    if (!injected && typeof fetch !== 'function') {
      throw new Error('No fetch implementation: pass fetchImpl for this runtime');
    }
    this.fetchImpl = injected ?? fetch;
    this.headers = { accept: 'application/json', ...(options.headers ?? {}) };
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      ...init,
      headers: {
        ...this.headers,
        ...(init.body ? { 'content-type': 'application/json' } : {}),
        ...(init.headers as Record<string, string> | undefined),
      },
    });
    const text = await response.text();
    let body: unknown = undefined;
    if (text) {
      try { body = JSON.parse(text); } catch { body = text; }
    }
    if (!response.ok) {
      const detail = body && typeof body === 'object' && 'detail' in body
        ? (body as { detail?: unknown }).detail : body;
      throw new AtlasHttpError(response.status, body, typeof detail === 'string' ? detail : undefined);
    }
    return body as T;
  }

  listConversations(): Promise<{ conversations?: ConversationSummary[] } & Record<string, unknown>> {
    return this.request('/api/conversations');
  }

  createConversation(title: string): Promise<ConversationSummary> {
    return this.request('/api/conversations', {
      method: 'POST', body: JSON.stringify({ title }),
    });
  }

  conversationMessages(conversationId: string): Promise<Record<string, unknown>> {
    return this.request(`/api/conversations/${encodeURIComponent(conversationId)}/messages`);
  }

  listModels(): Promise<{ models?: ModelSummary[] } & Record<string, unknown>> {
    return this.request('/api/models');
  }

  /** Bounded replay for a WebSocket sequence gap. */
  runEvents(runId: string, afterSequence = 0, limit = 200): Promise<RunEventPage> {
    const query = `after_sequence=${afterSequence}&limit=${limit}`;
    return this.request(`/api/runtime/runs/${encodeURIComponent(runId)}/events?${query}`);
  }
}

type EventListener = (frame: RuntimeServerFrame) => void;

export interface RuntimeSocketOptions extends AtlasHttpOptions {
  /** Injected for Node tests; defaults to the global WebSocket. */
  WebSocketImpl?: new (url: string) => WebSocketLike;
  /** Attach a bearer token / cookie header to the WebSocket upgrade. */
  protocols?: string | string[];
}

export interface WebSocketLike {
  send(data: string): void;
  close(code?: number, reason?: string): void;
  addEventListener(type: string, listener: (event: unknown) => void): void;
  removeEventListener(type: string, listener: (event: unknown) => void): void;
  readyState?: number;
}

/**
 * Runtime Event Protocol 1.2 client for `/ws/chat`: runs, sequence tracking,
 * gap repair, approvals and input answers.
 */
export class AtlasRuntimeClient {
  readonly http: AtlasHttpClient;
  readonly socketUrl: string;
  private readonly WebSocketImpl: new (url: string) => WebSocketLike;
  private readonly protocols?: string | string[];
  private socket: WebSocketLike | null = null;
  private readonly listeners = new Set<EventListener>();
  private lastSequence = new Map<string, number>();

  constructor(options: RuntimeSocketOptions) {
    this.http = new AtlasHttpClient(options);
    this.socketUrl = `${options.baseUrl.replace(/^http/i, 'ws').replace(/\/+$/, '')}/ws/chat`;
    const Impl = options.WebSocketImpl
      ?? (globalThis as { WebSocket?: new (url: string) => WebSocketLike }).WebSocket;
    if (!Impl) throw new Error('No WebSocket implementation: pass WebSocketImpl');
    this.WebSocketImpl = Impl;
    this.protocols = options.protocols;
  }

  connect(): Promise<this> {
    return new Promise((resolve, reject) => {
      const socket = new this.WebSocketImpl(this.socketUrl);
      const onOpen = () => { cleanup(); this.socket = socket; resolve(this); };
      const onError = (event: unknown) => {
        cleanup();
        reject(event instanceof Error ? event : new Error('WebSocket connection failed'));
      };
      const cleanup = () => {
        socket.removeEventListener('open', onOpen);
        socket.removeEventListener('error', onError);
      };
      socket.addEventListener('open', onOpen);
      socket.addEventListener('error', onError);
      socket.addEventListener('message', (event) => this.handleMessage(event));
      socket.addEventListener('close', () => {
        if (this.socket === socket) this.socket = null;
      });
    });
  }

  onFrame(listener: EventListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /** Convenience: only `agent_event` frames, in arrival order. */
  onAgentEvent(listener: (frame: RuntimeServerFrame) => void): () => void {
    return this.onFrame((frame) => {
      if (frame.type === 'agent_event') listener(frame);
    });
  }

  startRun(input: { runId: string; content: string; conversationId?: string; model?: string }): void {
    this.send({
      type: 'run.start', run_id: input.runId, content: input.content,
      ...(input.conversationId ? { conversation_id: input.conversationId } : {}),
      ...(input.model ? { model: input.model } : {}),
    });
  }

  resume(runId: string, afterSequence = this.lastSequence.get(runId) ?? 0): void {
    this.send({ type: 'resume', run_id: runId, after_sequence: afterSequence });
  }

  cancel(runId: string): void { this.send({ type: 'run.cancel', run_id: runId }); }
  pause(runId: string): void { this.send({ type: 'run.pause', run_id: runId }); }
  resumeRun(runId: string): void { this.send({ type: 'run.resume', run_id: runId }); }
  background(runId: string): void { this.send({ type: 'run.background', run_id: runId }); }
  foreground(runId: string): void { this.send({ type: 'run.foreground', run_id: runId }); }

  respondApproval(eventId: string, choice: 'allow_once' | 'allow_always' | 'deny'): void {
    this.send({ type: 'approval.response', event_id: eventId, choice });
  }

  respondInput(eventId: string, value: string): void {
    this.send({ type: 'input.response', event_id: eventId, value });
  }

  trustRules(runId: string, eventId: string, trust: boolean): void {
    this.send({ type: 'rules.trust', run_id: runId, event_id: eventId, trust });
  }

  /** Fetch missed frames after a sequence gap and update the tracker. */
  async repairGap(runId: string, afterSequence = this.lastSequence.get(runId) ?? 0): Promise<RunEventPage> {
    const page = await this.http.runEvents(runId, afterSequence);
    for (const event of page.events) {
      const sequence = Number(event.sequence ?? 0);
      if (sequence > (this.lastSequence.get(runId) ?? 0)) this.lastSequence.set(runId, sequence);
    }
    return page;
  }

  lastSeenSequence(runId: string): number {
    return this.lastSequence.get(runId) ?? 0;
  }

  close(): void {
    this.socket?.close();
    this.socket = null;
    this.listeners.clear();
  }

  private send(frame: RuntimeClientFrame): void {
    if (!this.socket) throw new Error('Runtime socket is not connected');
    this.socket.send(JSON.stringify(frame));
  }

  private handleMessage(event: unknown): void {
    const raw = (event as { data?: unknown })?.data ?? event;
    let frame: RuntimeServerFrame;
    try {
      frame = typeof raw === 'string' ? JSON.parse(raw) as RuntimeServerFrame : raw as RuntimeServerFrame;
    } catch {
      return;
    }
    if (!frame || typeof frame !== 'object' || typeof frame.type !== 'string') return;
    if (frame.type === 'agent_event') {
      const sequence = Number(frame.sequence ?? 0);
      if (Number.isFinite(sequence) && frame.run_id) {
        const previous = this.lastSequence.get(frame.run_id) ?? 0;
        if (sequence > previous) this.lastSequence.set(frame.run_id, sequence);
      }
    }
    for (const listener of this.listeners) {
      try { listener(frame); } catch { /* a listener never breaks the socket */ }
    }
  }
}