import { describe, expect, it } from 'vitest';
import {
  AtlasAppServer, JsonRpcConnection, JsonRpcProtocolError, WebSocketJsonRpcTransport,
  type JsonRpcId, type JsonRpcMessage, type JsonRpcTransport,
} from '../src/index.js';

class FakeTransport implements JsonRpcTransport {
  sent: Array<JsonRpcMessage | string> = [];
  private handlers = new Set<(message: JsonRpcMessage | string) => void>();
  private closeHandlers = new Set<(error?: Error) => void>();

  send(message: JsonRpcMessage | string): void { this.sent.push(message); }
  onMessage(handler: (message: JsonRpcMessage | string) => void): () => void {
    this.handlers.add(handler);
    return () => this.handlers.delete(handler);
  }
  onClose(handler: (error?: Error) => void): () => void {
    this.closeHandlers.add(handler);
    return () => this.closeHandlers.delete(handler);
  }
  receive(message: JsonRpcMessage): void { for (const handler of this.handlers) handler(message); }
  close(): void { for (const handler of this.closeHandlers) handler(new Error('closed')); }
}

function reply(transport: FakeTransport, id: JsonRpcId, result: unknown): void {
  transport.receive({ jsonrpc: '2.0', id, result });
}

describe('JsonRpcConnection', () => {
  it('correlates out-of-order responses and notifications', async () => {
    const transport = new FakeTransport();
    const connection = new JsonRpcConnection(transport);
    const events: unknown[] = [];
    connection.onNotification('session/event', (params) => events.push(params));

    const first = connection.request('tools/list', {});
    const second = connection.request('initialize', { protocolVersion: 1 });
    const sent = transport.sent as unknown as Array<{ id: number; method: string }>;
    expect(sent.map((message) => message.method)).toEqual(['tools/list', 'initialize']);

    reply(transport, sent[1]!.id, { protocolVersion: 1, capabilities: {} });
    reply(transport, sent[0]!.id, { tools: [{ type: 'function' }] });
    await expect(second).resolves.toMatchObject({ protocolVersion: 1 });
    await expect(first).resolves.toEqual({ tools: [{ type: 'function' }] });

    transport.receive({ jsonrpc: '2.0', method: 'session/event', params: { session_id: 's', event: { type: 'chunk' } } });
    expect(events).toEqual([{ session_id: 's', event: { type: 'chunk' } }]);
    connection.dispose();
  });

  it('rejects errors and closes pending requests', async () => {
    const transport = new FakeTransport();
    const connection = new JsonRpcConnection(transport);
    const request = connection.request('session/start', {});
    const sent = transport.sent[0] as { id: number };
    transport.receive({ jsonrpc: '2.0', id: sent.id, error: { code: -32002, message: 'version mismatch' } });
    await expect(request).rejects.toBeInstanceOf(JsonRpcProtocolError);

    const pending = connection.request('session/prompt', {});
    transport.close();
    await expect(pending).rejects.toThrow('closed');
  });
});

describe('AtlasAppServer', () => {
  it('initializes, starts a session, streams events and answers approvals', async () => {
    const transport = new FakeTransport();
    const client = new AtlasAppServer(transport);
    const events: string[] = [];
    const approvals: string[] = [];

    const initializing = client.initialize();
    const initializeCall = transport.sent[0] as { id: number };
    reply(transport, initializeCall.id, { protocolVersion: 1, serverInfo: { name: 'atlas', version: '0.1' }, capabilities: {} });
    await expect(initializing).resolves.toMatchObject({ protocolVersion: 1 });

    const starting = client.startSession({ workspace: 'C:/work' });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const startCall = transport.sent[1] as { id: number };
    reply(transport, startCall.id, { session_id: 's-1', conversation_id: 'c-1', workspace: 'C:/work' });
    await expect(starting).resolves.toMatchObject({ session_id: 's-1' });

    const prompting = client.prompt('s-1', 'hello', {
      onEvent: (event) => events.push(String(event.type)),
      onApproval: (request) => { approvals.push(request.tool_name); return 'allow'; },
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const promptCall = transport.sent[2] as { id: number };
    transport.receive({ jsonrpc: '2.0', method: 'session/event', params: { session_id: 's-1', event: { type: 'chunk' } } });
    transport.receive({ jsonrpc: '2.0', method: 'approval/request', params: { session_id: 's-1', event_id: 'e-1', tool_name: 'write', arguments: {} } });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const approval = transport.sent.find((message) => (message as { method?: string }).method === 'approval/response') as { params: { choice: string } };
    expect(approval.params.choice).toBe('allow');
    reply(transport, promptCall.id, { session_id: 's-1', text: 'done', status: 'completed' });
    await expect(prompting).resolves.toMatchObject({ status: 'completed', text: 'done' });
    expect(events).toEqual(['chunk']);
    expect(approvals).toEqual(['write']);
  });
});

describe('WebSocketJsonRpcTransport', () => {
  it('sends JSON strings and forwards message events', () => {
    const handlers = new Map<string, (event: unknown) => void>();
    const sent: string[] = [];
    const socket = {
      send: (data: string) => sent.push(data),
      close: () => undefined,
      addEventListener: (type: string, listener: (event: unknown) => void) => { handlers.set(type, listener); },
      removeEventListener: (type: string) => { handlers.delete(type); },
    };
    const transport = new WebSocketJsonRpcTransport(socket);
    const received: unknown[] = [];
    transport.onMessage((message) => received.push(message));
    transport.send({ jsonrpc: '2.0', method: 'ping' });
    expect(JSON.parse(sent[0]!)).toEqual({ jsonrpc: '2.0', method: 'ping' });
    handlers.get('message')?.({ data: '{"jsonrpc":"2.0","method":"pong"}' });
    expect(received).toEqual(['{"jsonrpc":"2.0","method":"pong"}']);
  });
});