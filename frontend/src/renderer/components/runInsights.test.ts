import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../types/runtime';
import { usageSummary } from './runInsights';

let seq = 0;
const usage = (data: Record<string, unknown>): AgentEvent => ({
  id: `e${++seq}`, runId: 'r1', sequence: seq, type: 'run.usage',
  timestamp: new Date(Date.UTC(2026, 10, 19, 10, 0, seq)).toISOString(), data,
});

describe('usageSummary image tokens', () => {
  it('sums the estimated visual tokens on top of provider-reported input', () => {
    const summary = usageSummary([
      usage({ request_id: 'a', input_tokens: 900, output_tokens: 10, surface_image_tokens: 422 }),
      usage({ request_id: 'b', input_tokens: 300, output_tokens: 5, surface_image_tokens: 184 }),
    ]);
    expect(summary).not.toBeNull();
    // Provider input stays the billed total; the grid estimate is a breakdown hint.
    expect(summary!.input).toBe(1200);
    expect(summary!.visual).toBe(606);
  });

  it('treats missing or non-numeric estimates as zero', () => {
    const summary = usageSummary([
      usage({ request_id: 'a', input_tokens: 10, output_tokens: 1 }),
      usage({ request_id: 'b', input_tokens: 20, output_tokens: 2, surface_image_tokens: 'lots' }),
    ]);
    expect(summary!.visual).toBe(0);
    expect(summary!.input).toBe(30);
  });
});