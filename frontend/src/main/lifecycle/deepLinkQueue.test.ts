import { describe, expect, it, vi } from 'vitest';
import {
  DEEP_LINK_QUEUE_LIMIT,
  DeepLinkQueue,
  findDeepLinkArgument,
  isDeepLinkArgument,
  parseAtlasProtocolLink,
  parseConversationHash,
  parseDeepLinkIntent,
} from './deepLinkQueue.js';

describe('atlas:// protocol links (parity with the existing contract)', () => {
  it('keeps conversation drafts and settings sections', () => {
    expect(parseAtlasProtocolLink('atlas://conversation/session_1?draft=hello')).toMatchObject({
      kind: 'route',
      route: { type: 'conversation', conversationId: 'session_1', draft: 'hello' },
    });
    expect(parseAtlasProtocolLink('atlas://settings/plugins')).toMatchObject({
      kind: 'route', route: { type: 'settings', section: 'plugins' },
    });
  });

  it('rejects ambiguous or credentialed URLs', () => {
    for (const url of [
      'atlas://user:pass@conversation/id',
      'atlas://conversation/id?draft=a&draft=b',
      'atlas://conversation/id?draft=a&other=1',
      'atlas://settings/unknown',
      'atlas://settings/plugins#x',
      'atlas://conversation/id#/c/other/t/2',
      'atlas://conversation/id?draft=a#/c/id/t/2',
      'atlas://share/token#x',
    ]) {
      expect(parseAtlasProtocolLink(url)).toBeNull();
    }
  });

  it('accepts a share import only when the source points at the same token', () => {
    const token = 'a'.repeat(24);
    expect(parseAtlasProtocolLink(`atlas://share/${token}?source=${encodeURIComponent(`https://atlas.example/api/shared/${token}`)}`))
      .toMatchObject({ kind: 'route', route: { type: 'share-import', token, shareUrl: `https://atlas.example/api/shared/${token}` } });
    expect(parseAtlasProtocolLink(`atlas://share/${token}?source=${encodeURIComponent('https://atlas.example/api/shared/other')}`)).toBeNull();
    expect(parseAtlasProtocolLink(`atlas://share/${token}?source=${encodeURIComponent('file:///etc/passwd')}`)).toBeNull();
  });

  it('turns a conversation turn hash into a window-layer intent', () => {
    expect(parseAtlasProtocolLink('atlas://conversation/session_1#/c/session_1/t/3')).toEqual({
      kind: 'conversation', conversationId: 'session_1', turnNumber: 3,
    });
  });
});

describe('conversation hash routes', () => {
  it('parses the renderer hash format with and without a turn', () => {
    expect(parseConversationHash('#/c/conv-42/t/5')).toEqual({ conversationId: 'conv-42', turnNumber: 5 });
    expect(parseConversationHash('/c/conv-42')).toEqual({ conversationId: 'conv-42' });
    expect(parseConversationHash('c/conv_42/')).toEqual({ conversationId: 'conv_42' });
  });

  it('rejects ids and turns the window layer would refuse anyway', () => {
    for (const hash of ['#/c/', '#/c/a/t/0', '#/c/a/t/1000001', '#/c/a/t/1.5', '#/c/a/b', '#/c/%2Fetc', '#/c/a.b/t/1', '#/settings/plugins']) {
      expect(parseConversationHash(hash)).toBeNull();
    }
  });

  it('routes a bare hash argument to the window layer instead of the renderer contract', () => {
    expect(parseDeepLinkIntent('#/c/conv-9/t/2')).toEqual({ kind: 'conversation', conversationId: 'conv-9', turnNumber: 2 });
    expect(parseDeepLinkIntent('')).toBeNull();
  });

  it('finds the deep link argument among flags', () => {
    expect(findDeepLinkArgument(['atlas.exe', '--background'])).toBeNull();
    expect(findDeepLinkArgument(['atlas.exe', '--background', 'atlas://settings/mcp'])).toBe('atlas://settings/mcp');
    expect(findDeepLinkArgument(['atlas.exe', '#/c/conv/t/1'])).toBe('#/c/conv/t/1');
    expect(isDeepLinkArgument('--no-sandbox')).toBe(false);
  });
});

describe('cold-start queue', () => {
  const conversationLink = (id: string, turn?: number) => `atlas://conversation/${id}${turn ? `#/c/${id}/t/${turn}` : ''}`;

  it('holds deep links until the app is ready, then opens conversations in order', () => {
    const openConversation = vi.fn();
    const queue = new DeepLinkQueue({ openConversation });
    expect(queue.receive(conversationLink('first', 2))).toBe(true);
    expect(queue.receive('atlas://settings/mcp')).toBe(true);
    expect(queue.size).toBe(2);
    expect(openConversation).not.toHaveBeenCalled();

    queue.markReady();
    expect(openConversation.mock.calls).toEqual([[{ conversationId: 'first', turnNumber: 2 }]]);
    // 路由型深链在渲染层订阅前不出队。
    expect(queue.size).toBe(1);
  });

  it('returns queued routes to the first subscriber and pushes later ones live', () => {
    const queue = new DeepLinkQueue();
    queue.receive('atlas://settings/mcp');
    queue.markReady();
    const deliver = vi.fn();
    const queued = queue.attach(deliver);
    expect(queued.map((route) => route.type)).toEqual(['settings']);
    expect(queue.size).toBe(0);
    expect(deliver).not.toHaveBeenCalled();

    queue.receive('atlas://settings/models');
    expect(deliver).toHaveBeenCalledWith(expect.objectContaining({ type: 'settings', section: 'models' }));
  });

  it('re-queues routes after the renderer detaches (reload) instead of dropping them', () => {
    const queue = new DeepLinkQueue();
    queue.markReady();
    const deliver = vi.fn();
    queue.attach(deliver);
    queue.detach();
    queue.receive('atlas://settings/mcp');
    expect(deliver).not.toHaveBeenCalled();
    expect(queue.pendingRouteList()).toHaveLength(1);
    expect(queue.attach(vi.fn()).map((route) => route.type)).toEqual(['settings']);
  });

  it('bounds the queue and keeps the newest links', () => {
    const queue = new DeepLinkQueue({ limit: 3 });
    queue.markReady();
    for (let index = 0; index < 5; index += 1) queue.receive(`atlas://settings/${['mcp', 'models', 'usage', 'limits', 'security'][index]}`);
    expect(queue.size).toBe(3);
    expect(queue.pendingRouteList().map((route) => route.type === 'settings' ? route.section : '')).toEqual(['usage', 'limits', 'security']);
    expect(DEEP_LINK_QUEUE_LIMIT).toBe(32);
  });

  it('rejects unparseable links without consuming queue space', () => {
    const queue = new DeepLinkQueue();
    expect(queue.receive('https://example.com')).toBe(false);
    expect(queue.receive('atlas://conversation/id?draft=a&draft=b')).toBe(false);
    expect(queue.size).toBe(0);
  });

  it('falls back to a renderer route when no window layer is attached', () => {
    const queue = new DeepLinkQueue();
    queue.markReady();
    queue.receive('#/c/conv-3/t/1');
    const delivered = queue.attach(vi.fn());
    expect(delivered).toEqual([expect.objectContaining({ type: 'conversation', conversationId: 'conv-3' })]);
  });

  it('flushes routes queued before ready to a subscriber attached later', () => {
    const queue = new DeepLinkQueue();
    queue.receive('atlas://settings/mcp');
    queue.markReady();
    const deliver = vi.fn();
    expect(queue.attach(deliver)).toHaveLength(1);
    queue.markReady();
    expect(deliver).not.toHaveBeenCalled();
  });
});