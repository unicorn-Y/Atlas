import { describe, expect, it } from 'vitest';
import { messagePaintWeight, messageStoreWeight, transcriptWindowStart } from './renderWeight';
import type { ConversationMessage } from '@atlas/backend-adapter';

const message = (content: string, role: string = 'assistant'): ConversationMessage => ({ id: content.slice(0, 5), conversation_id: 'c', role, content });
describe('render weight', () => {
  it('prices visible text by characters', () => {
    expect(messageStoreWeight(message('x'.repeat(513)))).toBe(2);
    expect(messagePaintWeight(message('x'.repeat(513)))).toBe(2);
  });
  it('prices a stored tool result as its collapsed row, preserving its full payload', () => {
    const tool = message('x'.repeat(5_000_000), 'tool');
    expect(messageStoreWeight(tool)).toBeGreaterThan(9000);
    expect(messagePaintWeight(tool)).toBe(1);
    expect(tool.content.length).toBe(5_000_000);
  });
  it('includes metadata tool calls as collapsed paint rows', () => {
    const assistant = { ...message('done'), metadata: { tool_calls: [{ id: 'a' }, { id: 'b' }] } };
    expect(messagePaintWeight(assistant)).toBe(3);
  });
  it('keeps a bounded recent suffix by visible weight', () => {
    expect(transcriptWindowStart([message('a'.repeat(512 * 70)), message('b'.repeat(512 * 70)), message('latest')], 100)).toBe(1);
  });
  it('restores the complete history when the render budget grows', () => {
    const messages = [message('old'), message('latest')];
    expect(transcriptWindowStart(messages, 2)).toBe(0);
  });
});
