import { describe, expect, it } from 'vitest';
import { resolveBootMode } from './entry';

describe('resolveBootMode', () => {
  it('keeps the legacy direct mount when no manifest was injected', () => {
    expect(resolveBootMode({ manifest: undefined, search: '' })).toEqual({ kind: 'legacy', reason: 'missing-manifest' });
    expect(resolveBootMode({ manifest: undefined, search: '?conversationId=abc' })).toEqual({ kind: 'legacy', reason: 'missing-manifest' });
  });

  it('honours the explicit legacy escape hatch even when a manifest exists', () => {
    expect(resolveBootMode({ manifest: { rev: 'r' }, search: '?atlasBoot=legacy' }))
      .toEqual({ kind: 'legacy', reason: 'forced-legacy' });
  });

  it('uses the injected manifest in the normal product entry', () => {
    const manifest = { rev: 'r' };
    expect(resolveBootMode({ manifest, search: '' })).toEqual({ kind: 'manifest', manifest, source: 'injected' });
    expect(resolveBootMode({ manifest: null, search: '' })).toEqual({ kind: 'manifest', manifest: null, source: 'injected' });
  });

  it('ignores unrelated query parameters', () => {
    expect(resolveBootMode({ manifest: { rev: 'r' }, search: '?atlasBoot=manifest' }))
      .toEqual({ kind: 'manifest', manifest: { rev: 'r' }, source: 'injected' });
  });
});