import { describe, expect, it } from 'vitest';
import {
  buildShareTurns, selectedTurnIds, selectTurnRange, toggleTurnSelection,
  turnSelectionQuery, turnSelectionSummary, validateTurnSelection,
} from './turnSelection';

const messages = [
  { role: 'user', content: '第一轮问题', created_at: '2026-11-29T10:00:00Z' },
  { role: 'assistant', content: '第一轮回答', created_at: '2026-11-29T10:01:00Z' },
  { role: 'user', content: '第二轮问题', created_at: '2026-11-29T10:02:00Z' },
  { role: 'assistant', content: '第二轮回答', created_at: '2026-11-29T10:03:00Z' },
  { role: 'tool', content: 'tool output', created_at: '2026-11-29T10:04:00Z' },
];

describe('conversation share turn selection', () => {
  it('groups a flat transcript into user turns with stable ids', () => {
    const turns = buildShareTurns(messages);
    expect(turns).toHaveLength(2);
    expect(turns[0]).toMatchObject({ id: '1', index: 1, title: '第一轮问题', messageCount: 2 });
    expect(turns[1].messageCount).toBe(3);
  });

  it('honours explicit turn ids and multimodal content', () => {
    const turns = buildShareTurns([
      { role: 'assistant', turn_id: 'alpha', content: [{ type: 'text', text: 'hello' }] },
      { role: 'user', turn_id: 'beta', content: 'world' },
    ]);
    expect(turns.map((turn) => turn.id)).toEqual(['alpha', 'beta']);
    expect(turns[0].title).toBe('hello');
  });

  it('toggles, ranges and serializes selections in transcript order', () => {
    const turns = buildShareTurns(messages);
    let selected = toggleTurnSelection(new Set<string>(), '2');
    expect([...selected]).toEqual(['2']);
    selected = selectTurnRange(turns, 1, 2);
    expect(selectedTurnIds(turns, selected)).toEqual(['1', '2']);
    expect(turnSelectionQuery(turns, selected)).toBe('turn_ids=1%2C2');
    expect(turnSelectionSummary(turns, selected)).toContain('已选 2/2 轮');
  });

  it('rejects empty selections and enforces the 500-turn cap', () => {
    expect(validateTurnSelection(new Set()).ok).toBe(false);
    const tooMany = new Set(Array.from({ length: 501 }, (_, index) => String(index)));
    const result = validateTurnSelection(tooMany);
    expect(result.ok).toBe(false);
    expect(result.message).toContain('500');
  });
});
