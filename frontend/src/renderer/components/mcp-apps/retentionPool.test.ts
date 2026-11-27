// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import { RetentionPool } from './retentionPool';

describe('RetentionPool', () => {
  it('keeps the configured newest hidden pages and releases idle pages', () => {
    let now = 0;
    const pool = new RetentionPool({ maxRetained: 2, idleMs: 100, now: () => now });
    const release = [vi.fn(), vi.fn(), vi.fn(), vi.fn()];
    for (let i = 0; i < 4; i += 1) pool.register({ id: String(i), visible: false, busy: false, lastActiveAt: i, release: release[i] });
    expect(release[0]).toHaveBeenCalledOnce();
    expect(release[1]).toHaveBeenCalledOnce();
    expect(pool.size).toBe(2);
    now = 200;
    expect(pool.collect()).toEqual(['2', '3']);
    expect(release[2]).toHaveBeenCalledOnce();
    expect(release[3]).toHaveBeenCalledOnce();
    pool.dispose();
  });

  it('does not release a visible or busy app', () => {
    const pool = new RetentionPool({ maxRetained: 0, idleMs: 0, now: () => 1000 });
    const release = vi.fn();
    pool.register({ id: 'active', visible: true, busy: false, lastActiveAt: 0, release });
    pool.register({ id: 'busy', visible: false, busy: true, lastActiveAt: 0, release });
    expect(release).not.toHaveBeenCalled();
    expect(pool.size).toBe(2);
    pool.dispose();
  });
});
