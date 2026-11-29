import { JsonRpcConnection } from './jsonrpc.js';
import {
  ATLAS_PROTOCOL_VERSION,
  type AppServerInfo,
  type AppServerSession,
  type ApprovalRequest,
  type AtlasAgentEvent,
  type InputRequest,
  type PromptResult,
  type SessionEventNotification,
  type UserQuestionCancelled,
} from './protocol.js';
import type { JsonRpcTransport } from './transport.js';

export interface PromptOptions {
  /** Called for every `session/event` that belongs to this prompt's session. */
  onEvent?: (event: AtlasAgentEvent) => void;
  /** Answer approval requests inline; return undefined to leave them to listeners. */
  onApproval?: (request: ApprovalRequest) => Promise<'allow' | 'deny'> | 'allow' | 'deny' | undefined;
  /** Answer input requests inline; return undefined to answer later explicitly. */
  onInput?: (request: InputRequest) => Promise<string | undefined> | string | undefined;
  timeoutMs?: number;
}

/**
 * Typed client for the Atlas app-server protocol v1.
 *
 * ```ts
 * const client = new AtlasAppServer(new WebSocketJsonRpcTransport(socket));
 * await client.initialize();
 * const session = await client.startSession({ workspace: '/work' });
 * const result = await client.prompt(session.session_id, 'Summarize the diff', {
 *   onEvent: (event) => console.log(event.type),
 * });
 * ```
 */
export class AtlasAppServer {
  readonly connection: JsonRpcConnection;
  private initialized: AppServerInfo | null = null;
  private readonly eventHandlers = new Set<(event: AtlasAgentEvent, sessionId: string) => void>();
  private readonly approvalHandlers = new Set<(request: ApprovalRequest) => void>();
  private readonly inputHandlers = new Set<(request: InputRequest) => void>();
  private readonly questionCancelledHandlers = new Set<(event: UserQuestionCancelled) => void>();

  constructor(transport: JsonRpcTransport) {
    this.connection = new JsonRpcConnection(transport);
    this.connection.onNotification('session/event', (params) => {
      const notification = params as SessionEventNotification;
      if (!notification || typeof notification !== 'object') return;
      for (const handler of this.eventHandlers) handler(notification.event, notification.session_id);
    });
    this.connection.onNotification('approval/request', (params) => {
      for (const handler of this.approvalHandlers) handler(params as ApprovalRequest);
    });
    this.connection.onNotification('input/request', (params) => {
      for (const handler of this.inputHandlers) handler(params as InputRequest);
    });
    this.connection.onNotification('user-question.cancelled', (params) => {
      for (const handler of this.questionCancelledHandlers) handler(params as UserQuestionCancelled);
    });
  }

  async initialize(protocolVersion: number = ATLAS_PROTOCOL_VERSION): Promise<AppServerInfo> {
    if (this.initialized) return this.initialized;
    const info = await this.connection.request<AppServerInfo>('initialize', { protocolVersion });
    this.initialized = info;
    return info;
  }

  get info(): AppServerInfo | null {
    return this.initialized;
  }

  async listTools(): Promise<Array<Record<string, unknown>>> {
    const result = await this.connection.request<{ tools?: Array<Record<string, unknown>> }>('tools/list', {});
    return result.tools ?? [];
  }

  async startSession(options: { workspace?: string; conversation_id?: string } = {}): Promise<AppServerSession> {
    await this.initialize();
    return this.connection.request<AppServerSession>('session/start', options);
  }

  /** Run one prompt and collect `session/event` notifications until the run settles. */
  async prompt(sessionId: string, prompt: string, options: PromptOptions = {}): Promise<PromptResult> {
    await this.initialize();
    if (!prompt.trim()) throw new Error('prompt must not be empty');
    const offEvent = options.onEvent
      ? this.connection.onNotification('session/event', (params) => {
        const notification = params as SessionEventNotification;
        if (notification?.session_id === sessionId) options.onEvent?.(notification.event);
      })
      : () => undefined;
    const offApproval = options.onApproval
      ? this.connection.onNotification('approval/request', (params) => {
        const request = params as ApprovalRequest;
        if (request?.session_id !== sessionId) return;
        void Promise.resolve(options.onApproval?.(request)).then((choice) => {
          if (choice) return this.respondApproval(request.event_id, choice);
          return undefined;
        }).catch(() => undefined);
      })
      : () => undefined;
    const offInput = options.onInput
      ? this.connection.onNotification('input/request', (params) => {
        const request = params as InputRequest;
        if (request?.session_id !== sessionId) return;
        void Promise.resolve(options.onInput?.(request)).then((value) => {
          if (value !== undefined) return this.respondInput(request.request_id, value);
          return undefined;
        }).catch(() => undefined);
      })
      : () => undefined;
    try {
      return await this.connection.request<PromptResult>(
        'session/prompt', { session_id: sessionId, prompt }, options.timeoutMs ?? 0,
      );
    } finally {
      offEvent();
      offApproval();
      offInput();
    }
  }

  async cancelSession(sessionId: string): Promise<{ cancelled: boolean }> {
    return this.connection.request('session/cancel', { session_id: sessionId });
  }

  async closeSession(sessionId: string): Promise<{ closed: true }> {
    return this.connection.request('session/close', { session_id: sessionId });
  }

  async respondApproval(eventId: string, choice: 'allow' | 'deny'): Promise<{ accepted: true }> {
    return this.connection.request('approval/response', { event_id: eventId, choice });
  }

  async respondInput(requestId: string, value: string): Promise<{ accepted: true }> {
    return this.connection.request('input/response', { request_id: requestId, value });
  }

  onEvent(handler: (event: AtlasAgentEvent, sessionId: string) => void): () => void {
    this.eventHandlers.add(handler);
    return () => this.eventHandlers.delete(handler);
  }

  onApprovalRequest(handler: (request: ApprovalRequest) => void): () => void {
    this.approvalHandlers.add(handler);
    return () => this.approvalHandlers.delete(handler);
  }

  onInputRequest(handler: (request: InputRequest) => void): () => void {
    this.inputHandlers.add(handler);
    return () => this.inputHandlers.delete(handler);
  }

  onQuestionCancelled(handler: (event: UserQuestionCancelled) => void): () => void {
    this.questionCancelledHandlers.add(handler);
    return () => this.questionCancelledHandlers.delete(handler);
  }

  close(): void {
    this.connection.dispose();
  }
}