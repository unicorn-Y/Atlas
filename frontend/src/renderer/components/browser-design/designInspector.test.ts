import { describe, expect, it } from 'vitest';
import { classifyDesignToken, createDesignPatch, serializeDesignPatches, type DesignToken } from './designInspector';

describe('browser design inspector helpers', () => {
  it('classifies common root design tokens', () => {
    expect(classifyDesignToken('--brand-color', '#aabbcc')).toBe('color');
    expect(classifyDesignToken('--font-body', 'Inter, sans-serif')).toBe('font');
    expect(classifyDesignToken('--space-md', '1rem')).toBe('spacing');
    expect(classifyDesignToken('--card-radius', '8px')).toBe('radius');
  });

  it('creates a safe structured patch only for an existing changed token', () => {
    const tokens: DesignToken[] = [{ name: '--space-md', value: '1rem', category: 'spacing' }];
    expect(createDesignPatch(tokens, '--space-md', ' 2rem; } body { color:red')).toEqual({
      property: '--space-md', before: '1rem', after: '2rem body color:red', category: 'spacing',
    });
    expect(createDesignPatch(tokens, 'color', 'red')).toBeNull();
    expect(createDesignPatch(tokens, '--missing', '2rem')).toBeNull();
    expect(createDesignPatch(tokens, '--space-md', '1rem')).toBeNull();
  });

  it('serializes a portable patch manifest', () => {
    const patch = createDesignPatch([{ name: '--brand', value: 'blue', category: 'color' }], '--brand', 'navy')!;
    expect(JSON.parse(serializeDesignPatches([patch], 'https://example.test'))).toMatchObject({
      kind: 'css-variable-patch', target: ':root', url: 'https://example.test', patches: [{ property: '--brand', after: 'navy' }],
    });
  });
});
