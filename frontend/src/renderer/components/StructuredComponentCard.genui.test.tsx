import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../types/runtime';
import { structuredComponent } from './StructuredComponentCard';

const PATH = 'C:\\work\\.atlas\\visualize\\demo-chart.html';

function event(kind: string, data: Record<string, unknown>, title?: string): AgentEvent {
  return { id: 'e1', runId: 'r1', sequence: 1, type: 'component.push', timestamp: '', data: { component_id: 'c1', kind, data, ...(title === undefined ? {} : { title }) } };
}

describe('StructuredComponentCard Gen UI kind', () => {
  it('accepts a strict gen-ui reference under data.reference', () => {
    const item = structuredComponent(event('gen-ui', { reference: { path: PATH, title: 'Demo Chart' } }));
    expect(item?.kind).toBe('gen-ui');
    expect(item?.data.reference).toEqual({ path: PATH, title: 'Demo Chart' });
  });

  it('accepts a direct reference payload without an outer title', () => {
    const item = structuredComponent(event('gen-ui', { path: PATH }));
    expect(item?.title).toBe('可视化');
  });

  it('rejects malformed references', () => {
    expect(structuredComponent(event('gen-ui', { reference: { path: 'relative.html' } }))).toBeNull();
    expect(structuredComponent(event('gen-ui', { reference: { path: PATH, extra: true } }))).toBeNull();
  });
});
