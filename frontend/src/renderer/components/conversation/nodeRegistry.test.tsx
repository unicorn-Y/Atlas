import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import type { TimelineRowContext } from '../ConversationActivity';
import { buildTimeline, type TimelineItem } from '../timeline';
import { ConversationNodeRenderer } from './ConversationNodeRenderer';
import {
  conversationNodeRevision,
  listRegisteredConversationNodeKinds,
  registerConversationNode,
  resolveConversationNode,
  subscribeConversationNodes,
} from './nodeRegistry';

const context = { events: [], store: {}, username: 'User', setTab: () => undefined, busy: false } as unknown as TimelineRowContext;

function render(item: TimelineItem, fallback?: string): string {
  return renderToStaticMarkup(<ConversationNodeRenderer item={item} context={context} firstInTurn={false} last={false} fallback={fallback} />);
}

describe('conversation node registry', () => {
  it('keeps the built-in kinds owned by the authoritative table', () => {
    const revision = conversationNodeRevision();
    expect(() => registerConversationNode({ kind: 'user', renderer: () => null })).toThrow('already registered');
    expect(() => registerConversationNode({ kind: 'reply', renderer: () => null }, { override: true })).toThrow('already registered');
    expect(conversationNodeRevision()).toBe(revision);
    expect(listRegisteredConversationNodeKinds()).toEqual(expect.arrayContaining(['user', 'reply', 'done']));
    expect(resolveConversationNode({ kind: 'user', id: 'u1', content: 'hi' })).toEqual({ source: 'builtin', kind: 'user' });
    // Built-in content still renders through the shared TimelineRow.
    expect(render({ kind: 'user', id: 'u1', content: 'hello keyed registry' })).toContain('hello keyed registry');
  });

  it('renders extension nodes by kind, rejects duplicates, and unregisters with the disposer', () => {
    const dispose = registerConversationNode({
      kind: 'conv-test-card',
      renderer: ({ item }) => <strong>{item.kind === 'extension' ? String(item.data.label ?? '') : ''}</strong>,
    });
    const item: TimelineItem = { kind: 'extension', id: 'ext-1', nodeType: 'conv-test-card', data: { label: 'extension keyed' } };
    expect(render(item)).toContain('extension keyed');
    expect(resolveConversationNode(item)).toMatchObject({ source: 'extension', kind: 'conv-test-card' });

    expect(() => registerConversationNode({ kind: 'conv-test-card', renderer: () => null })).toThrow('already registered');
    dispose();
    expect(render(item, 'nothing registered')).toContain('nothing registered');
    expect(resolveConversationNode(item)).toBeNull();
  });

  it('supports overriding extension renderers and restores the previous definition on dispose', () => {
    const first = registerConversationNode({
      kind: 'conv-test-override',
      renderer: ({ item }) => <em>{item.kind === 'extension' ? String(item.data.label ?? '') : ''} first</em>,
    });
    const item: TimelineItem = { kind: 'extension', id: 'ext-o', nodeType: 'conv-test-override', data: { label: 'value' } };
    expect(render(item)).toContain('value first');

    const second = registerConversationNode({
      kind: 'conv-test-override',
      renderer: ({ item }) => <strong>{item.kind === 'extension' ? String(item.data.label ?? '') : ''} second</strong>,
    }, { override: true });
    expect(render(item)).toContain('value second');

    second();
    expect(render(item)).toContain('value first');
    first();
    expect(render(item)).toBe('');
  });

  it('shares the event-claim table with the built-in timeline', () => {
    const claimed: AgentEvent = {
      id: 'safety-2', runId: 'r1', sequence: 1, type: 'safety.reviewed',
      timestamp: '2026-11-24T10:00:00Z', data: { verdict: 'allow', reason: 'no secrets' },
    };
    expect(buildTimeline([claimed])).toEqual([]);
    const dispose = registerConversationNode({
      kind: 'conv-test-safety',
      match: (event) => event.type === 'safety.reviewed',
      renderer: ({ item }) => <strong>{item.kind === 'extension' ? String(item.data.verdict ?? '') : ''}</strong>,
    });
    try {
      const items = buildTimeline([claimed]);
      expect(items).toHaveLength(1);
      expect(items[0]).toMatchObject({ kind: 'extension', nodeType: 'conv-test-safety' });
      expect(render(items[0])).toContain('allow');
    } finally {
      dispose();
    }
    expect(buildTimeline([claimed])).toEqual([]);
  });

  it('notifies subscribers and bumps the revision on register/unregister', () => {
    const listener = vi.fn();
    const unsubscribe = subscribeConversationNodes(listener);
    const before = conversationNodeRevision();
    const dispose = registerConversationNode({ kind: 'conv-test-revision', renderer: () => null });
    expect(conversationNodeRevision()).toBeGreaterThan(before);
    expect(listener).toHaveBeenCalledTimes(1);
    dispose();
    expect(conversationNodeRevision()).toBeGreaterThan(before + 1);
    expect(listener).toHaveBeenCalledTimes(2);
    unsubscribe();
  });

  it('rejects an empty kind', () => {
    expect(() => registerConversationNode({ kind: '   ', renderer: () => null })).toThrow('Conversation node kind is required');
  });

  it('returns the fallback when an extension kind was never registered', () => {
    const item: TimelineItem = { kind: 'extension', id: 'ext-unknown', nodeType: 'unknown-card', data: {} };
    expect(resolveConversationNode(item)).toBeNull();
    expect(render(item, 'unknown node fallback')).toContain('unknown node fallback');
    expect(render(item)).toBe('');
  });
});