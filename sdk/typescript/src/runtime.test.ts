import { describe, expect, it, vi } from 'vitest';
import { AtlasHttpClient, AtlasHttpError, AtlasRuntimeClient } from '../src/index.js';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status, headers: { 'content-type': 'application/json' },
  });
}

class FakeSocket {
  static last: FakeSocket | null = null;
  sent: string[] = [];
  private handlers = new Map<string, Set<(event: unknown) => void>>();

  constructor(public url: string) {
    FakeSocket.last = this;
    queueMicrotask(() => this.emit('open', {}));
  }

  addEventListener(type: string, listener: (event: unknown) => void): void {
    const set = this.handlers.get(type) ?? new Set();
    set.add(listener);
    this.handlers.set(type, set);
  }

  removeEventListener(type: string, listener: (event: unknown) => void): void {
    this.handlers.get(type)?.delete(listener);
  }

  send(data: string): void { this.sent.push(data); }
  close(): void { this.emit('close', {}); }
  emit(type: string, event: unknown): void { for (const listener of this.handlers.get(type) ?? []) listener(event); }
}

describe('AtlasHttpClient', () => {
  it('builds conversation, model and event-page requests', async () => {
    const calls: string[] = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push(`${init?.method ?? 'GET'} ${url}`);
      if (url.endsWith('/api/conversations') && init?.method === 'POST') {
        expect(JSON.parse(String(init.body))).toEqual({ title: 'New chat' });
        return jsonResponse({ id: 'c-1', title: 'New chat' });
      }
      if (url.endsWith('/api/conversations')) return jsonResponse({ conversations: [{ id: 'c-1' }] });
      if (url.endsWith('/api/models')) return jsonResponse({ models: [{ id: 'deepseek-chat' }] });
      if (url.includes('/api/runtime/runs/run-1/events')) {
        return jsonResponse({ events: [{ sequence: 3 }], next_cursor: 3, cursor: 3 });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    }) as unknown as typeof fetch;
    const client = new AtlasHttpClient({ baseUrl: 'http://atlas/', fetchImpl });

    await expect(client.listConversations()).resolves.toMatchObject({ conversations: [{ id: 'c-1' }] });
    await expect(client.createConversation('New chat')).resolves.toMatchObject({ id: 'c-1' });
    await expect(client.listModels()).resolves.toMatchObject({ models: [{ id: 'deepseek-chat' }] });
    await expect(client.runEvents('run-1', 2, 50)).resolves.toMatchObject({ next_cursor: 3 });
    expect(calls).toEqual([
      'GET http://atlas/api/conversations',
      'POST http://atlas/api/conversations',
      'GET http://atlas/api/models',
      'GET http://atlas/api/runtime/runs/run-1/events?after_sequence=2&limit=50',
    ]);
  });

  it('surfaces status and detail on failures', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ detail: '会话不存在' }, 404)) as unknown as typeof fetch;
    const client = new AtlasHttpClient({ baseUrl: 'http://atlas', fetchImpl });
    await expect(client.conversationMessages('missing')).rejects.toMatchObject({
      name: 'AtlasHttpError', status: 404, message: '会话不存在',
    } satisfies Partial<AtlasHttpError>);
  });
});

describe('AtlasRuntimeClient', () => {
  it('connects, tracks sequences and emits frames', async () => {
    const client = await new AtlasRuntimeClient({
      baseUrl: 'http://127.0.0.1:8765', WebSocketImpl: FakeSocket as never,
    }).connect();
    expect(FakeSocket.last?.url).toBe('ws://127.0.0.1:8765/ws/chat');
    const frames: string[] = [];
    client.onAgentEvent((frame) => frames.push(`${frame.type}:${frame.sequence}`));
    client.startRun({ runId: 'run-1', content: 'hello', conversationId: 'c-1' });
    expect(JSON.parse(FakeSocket.last!.sent[0]!)).toEqual({
      type: 'run.start', run_id: 'run-1', content: 'hello', conversation_id: 'c-1',
    });

    FakeSocket.last!.emit('message', {
      data: JSON.stringify({ type: 'agent_event', run_id: 'run-1', sequence: 4, event: 'chunk', data: {} }),
    });
    expect(frames).toEqual(['agent_event:4']);
    expect(client.lastSeenSequence('run-1')).toBe(4);

    client.respondApproval('e-1', 'allow_once');
    expect(JSON.parse(FakeSocket.last!.sent[1]!)).toEqual({
      type: 'approval.response', event_id: 'e-1', choice: 'allow_once',
    });
    client.close();
  });

  it('repairs a sequence gap through the HTTP replay endpoint', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({
      events: [{ sequence: 5 }, { sequence: 6 }], next_cursor: 6, cursor: 6,
    })) as unknown as typeof fetch;
    const client = await new AtlasRuntimeClient({
      baseUrl: 'http://atlas', WebSocketImpl: FakeSocket as never, fetchImpl,
    }).connect();
    const page = await client.repairGap('run-1', 3);
    expect(page.events).toHaveLength(2);
    expect(client.lastSeenSequence('run-1')).toBe(6);
    expect(String((fetchImpl as unknown as { mock: { calls: unknown[][] } }).mock.calls[0]![0]))
      .toContain('after_sequence=3');
  });
});