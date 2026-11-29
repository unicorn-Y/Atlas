import type { JsonRpcMessage } from './protocol.js';

/**
 * Minimal duplex used by the JSON-RPC client. Implementations only need to
 * move already-serialised line/object messages; framing belongs to them.
 */
export interface JsonRpcTransport {
  send(message: JsonRpcMessage | string): void | Promise<void>;
  onMessage(handler: (message: JsonRpcMessage | string) => void): () => void;
  onClose?(handler: (error?: Error) => void): () => void;
  close?(): void;
}

export interface WebSocketLike {
  readyState?: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  addEventListener?(type: string, listener: (event: unknown) => void): void;
  removeEventListener?(type: string, listener: (event: unknown) => void): void;
  on?(type: string, listener: (...args: unknown[]) => void): void;
  off?(type: string, listener: (...args: unknown[]) => void): void;
}

function subscribe(socket: WebSocketLike, type: string, listener: (event: unknown) => void): () => void {
  if (socket.addEventListener && socket.removeEventListener) {
    socket.addEventListener(type, listener);
    return () => socket.removeEventListener?.(type, listener);
  }
  if (socket.on && socket.off) {
    socket.on(type, listener);
    return () => socket.off?.(type, listener);
  }
  return () => undefined;
}

/** JSON-RPC over a WebSocket, MessagePort-backed socket, or test double. */
export class WebSocketJsonRpcTransport implements JsonRpcTransport {
  private readonly socket: WebSocketLike;

  constructor(socket: WebSocketLike) {
    this.socket = socket;
  }

  send(message: JsonRpcMessage | string): void {
    this.socket.send(typeof message === 'string' ? message : JSON.stringify(message));
  }

  onMessage(handler: (message: JsonRpcMessage | string) => void): () => void {
    return subscribe(this.socket, 'message', (event) => {
      const data = (event as { data?: unknown })?.data ?? event;
      handler(typeof data === 'string' ? data : data as JsonRpcMessage);
    });
  }

  onClose(handler: (error?: Error) => void): () => void {
    const offClose = subscribe(this.socket, 'close', () => handler(new Error('transport closed')));
    const offError = subscribe(this.socket, 'error', (event) => {
      handler(event instanceof Error ? event : new Error('transport error'));
    });
    return () => { offClose(); offError(); };
  }

  close(): void {
    this.socket.close();
  }
}

export interface MessagePortLike {
  postMessage(message: unknown): void;
  addEventListener?(type: string, listener: (event: unknown) => void): void;
  removeEventListener?(type: string, listener: (event: unknown) => void): void;
  start?(): void;
  close?(): void;
}

/** JSON-RPC over a browser `MessagePort` (channel to an embedded relay). */
export class MessagePortJsonRpcTransport implements JsonRpcTransport {
  private readonly port: MessagePortLike;

  constructor(port: MessagePortLike) {
    this.port = port;
    this.port.start?.();
  }

  send(message: JsonRpcMessage | string): void {
    this.port.postMessage(message);
  }

  onMessage(handler: (message: JsonRpcMessage | string) => void): () => void {
    const listener = (event: unknown) => {
      const data = (event as { data?: unknown })?.data ?? event;
      handler(typeof data === 'string' ? data : data as JsonRpcMessage);
    };
    if (this.port.addEventListener && this.port.removeEventListener) {
      this.port.addEventListener('message', listener);
      return () => this.port.removeEventListener?.('message', listener);
    }
    return () => undefined;
  }

  onClose(handler: (error?: Error) => void): () => void {
    const listener = () => handler(new Error('message port closed'));
    if (this.port.addEventListener && this.port.removeEventListener) {
      this.port.addEventListener('messageerror', listener);
      return () => this.port.removeEventListener?.('messageerror', listener);
    }
    return () => undefined;
  }

  close(): void {
    this.port.close?.();
  }
}