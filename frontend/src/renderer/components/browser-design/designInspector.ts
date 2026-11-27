export type DesignTokenCategory = 'color' | 'font' | 'spacing' | 'radius' | 'other';

export interface DesignToken {
  name: string;
  value: string;
  category: DesignTokenCategory;
}

export interface DesignTokenPatch {
  property: string;
  before: string;
  after: string;
  category: DesignTokenCategory;
}

export function classifyDesignToken(name: string, value: string): DesignTokenCategory {
  const key = name.toLowerCase();
  if (/color|colour|bg|background|foreground|surface|border|accent|brand|text/.test(key)
    || /^(#|rgb\(|rgba\(|hsl\(|hsla\(|oklch\()/i.test(value.trim())) return 'color';
  if (/font|type|family|weight|line-height/.test(key)) return 'font';
  if (/radius|rounded/.test(key)) return 'radius';
  if (/space|spacing|gap|gutter|padding|margin|size/.test(key)
    || /^-?(\d*\.)?\d+(px|rem|em|vw|vh|%)$/i.test(value.trim())) return 'spacing';
  return 'other';
}

export function normalizeTokenValue(value: string): string {
  return value.trim().replace(/[;{}]/g, ' ').replace(/\s+/g, ' ').slice(0, 240);
}

export function createDesignPatch(before: DesignToken[], name: string, value: string): DesignTokenPatch | null {
  if (!/^--[\w-]+$/.test(name)) return null;
  const after = normalizeTokenValue(value);
  if (!after) return null;
  const current = before.find((token) => token.name === name);
  if (!current || current.value === after) return null;
  return { property: name, before: current.value, after, category: current.category };
}

export function applyDesignPatch(tokens: DesignToken[], patch: DesignTokenPatch): DesignToken[] {
  return tokens.map((token) => token.name === patch.property ? { ...token, value: patch.after } : token);
}

export function serializeDesignPatches(patches: DesignTokenPatch[], url: string): string {
  return JSON.stringify({ kind: 'css-variable-patch', url, target: ':root', patches }, null, 2);
}
