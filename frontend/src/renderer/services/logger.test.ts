import { describe, expect, it, vi } from 'vitest';
import {
  createRendererLogger, sanitizeLogFields, RENDERER_LOG_RING,
} from './logger';

describe('renderer logger', () => {
  it('keeps only bounded scalar fields', () => {
    const fields = sanitizeLogFields({
      message: 'x'.repeat(999),
      count: 2,
      ok: true,
      nested: { leaked: 'secret' },
      list: [1, 2],
    });
    expect((fields.message as string).length).toBe(300);
    expect(fields.count).toBe(2);
    expect(fields.ok).toBe(true);
    expect(fields).not.toHaveProperty('nested');
    expect(fields).not.toHaveProperty('list');
  });

  it('batches to the sink and clears only on success', async () => {
    const sink = vi.fn(async () => false);
    const logger = createRendererLogger({
      sink, storage: null, minLevel: 'debug', now: () => new Date('2026-11-29T10:00:00Z'),
    });
    logger.log('info', 'renderer.test', { n: 1 });
    expect(await logger.flush()).toBe(0);
    expect(logger.lines()).toHaveLength(1);

    sink.mockResolvedValueOnce(true);
    expect(await logger.flush()).toBe(1);
    expect(logger.lines()).toHaveLength(0);
    expect(sink).toHaveBeenCalledTimes(2);
  });

  it('drops the oldest lines when the ring is full', () => {
    const logger = createRendererLogger({
      sink: async () => true, storage: null, minLevel: 'debug', random: () => 0.5,
    });
    for (let index = 0; index < RENDERER_LOG_RING + 5; index += 1) {
      logger.log('info', `event-${index}`);
    }
    const lines = logger.lines();
    expect(lines).toHaveLength(RENDERER_LOG_RING);
    expect(lines[0].event).toBe('event-5');
    expect(logger.dropped).toBe(5);
    expect(lines.every((line) => line.correlation_id.startsWith('rnd-'))).toBe(true);
  });

  it('respects the configured minimum level', () => {
    const logger = createRendererLogger({ sink: async () => true, storage: null, minLevel: 'warn' });
    logger.log('debug', 'debug.event');
    logger.log('info', 'info.event');
    logger.log('warn', 'warn.event');
    expect(logger.lines().map((line) => line.event)).toEqual(['warn.event']);
  });
});