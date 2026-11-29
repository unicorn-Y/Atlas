import { describe, expect, it } from 'vitest';
import { createDesktopLogger, desktopLogPath } from './logger.js';

describe('electron desktop logger', () => {
  it('writes redacted JSONL records to the injected sink', () => {
    const lines: string[] = [];
    const logger = createDesktopLogger('C:/atlas/data/logs/electron.log', {
      now: () => new Date('2026-11-29T10:00:00Z'),
      append: (_file: string, line: string) => { lines.push(line); },
    });
    logger.error('desktop.backend-exit', {
      message: 'failed with api_key=super-secret and Authorization: Bearer abc.def',
      code: 1,
      detail: { nested: 'dropped' },
    });
    expect(lines).toHaveLength(1);
    const record = JSON.parse(lines[0]);
    expect(record.process).toBe('electron');
    expect(record.level).toBe('error');
    expect(record.event).toBe('desktop.backend-exit');
    expect(record.code).toBe(1);
    expect(record.message).not.toContain('super-secret');
    expect(record.message).not.toContain('abc.def');
    expect(record).not.toHaveProperty('detail');
  });

  it('places electron.log beside the backend log', () => {
    expect(desktopLogPath('C:/atlas/data/logs/backend-stdio.log'))
      .toMatch(/data[\\/]logs[\\/]electron\.log$/);
  });
});