import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  APP_THEME_ATTRIBUTE, INSPECTOR_ROOT_ATTRIBUTE, INSPECTOR_SLOT_ATTRIBUTE, appThemeIds,
  globalThemeRegionIds, globalThemeRegions, globalThemeVariables, inspectorCssVars,
  inspectorSlotAttributes, inspectorSlotIds, inspectorSlotThemes, inspectorTokens, isInspectorSlot,
} from './tokens';

const CSS = readFileSync(new URL('./theme.css', import.meta.url), 'utf8');
const APP_CSS = readFileSync(new URL('../styles/app.css', import.meta.url), 'utf8');

function themeBlock(selector: string): string {
  const start = APP_CSS.indexOf(selector);
  expect(start, `${selector} block`).toBeGreaterThanOrEqual(0);
  const end = APP_CSS.indexOf('\n}', start);
  expect(end, `${selector} block end`).toBeGreaterThan(start);
  return APP_CSS.slice(start, end);
}

const THEME_BLOCKS = {
  light: themeBlock(':root, [data-theme=light]'),
  aurora: themeBlock('[data-theme=aurora]'),
  dark: themeBlock('[data-theme=dark]'),
  zai: themeBlock('[data-theme=zai]'),
};

describe('Inspector design tokens', () => {
  it('covers every required token group with non-empty values', () => {
    for (const group of ['color', 'space', 'radius', 'type', 'tone'] as const) {
      const values = inspectorTokens[group];
      expect(Object.keys(values).length).toBeGreaterThan(0);
      for (const [name, value] of Object.entries(values)) {
        expect(typeof value, `${group}.${name}`).toBe('string');
        expect(String(value).trim(), `${group}.${name}`).not.toBe('');
      }
    }
  });

  it('keeps every colour on a CSS variable so themes cannot drift', () => {
    for (const [name, value] of Object.entries(inspectorTokens.color)) {
      expect(value, name).toMatch(/^var\(--[a-z0-9-]+\)$/);
    }
    for (const [name, value] of Object.entries(inspectorTokens.tone)) {
      expect(value, name).toMatch(/^var\(--[a-z0-9-]+\)$/);
    }
  });

  it('declares the five converged slots and their accent variables in the stylesheet', () => {
    expect(inspectorSlotIds).toEqual(['stats', 'approvals', 'trajectory', 'goals', 'preview']);
    for (const slot of inspectorSlotIds) {
      expect(CSS).toContain(`[data-atlas-inspector][data-inspector-slot="${slot}"]`);
      expect(CSS).toContain(inspectorSlotThemes[slot].cssAccent);
      expect(isInspectorSlot(slot)).toBe(true);
    }
    expect(isInspectorSlot('terminal')).toBe(false);
    expect(isInspectorSlot('custom:metrics')).toBe(false);
  });

  it('produces inline variables for the root and per-slot accents', () => {
    const base = inspectorCssVars();
    expect(base['--inspector-surface']).toBe('var(--bg)');
    expect(base['--inspector-accent']).toBe('var(--brand)');
    expect(inspectorCssVars('trajectory')['--inspector-accent']).toBe('var(--info)');
    expect(inspectorCssVars('goals')['--inspector-accent']).toBe('var(--ok)');
    // Extension tabs get the base theme rather than an unknown CSS variable.
    expect(inspectorCssVars('custom:metrics')['--inspector-accent']).toBe('var(--brand)');
    for (const [name, value] of Object.entries(base)) {
      expect(name.startsWith('--inspector-'), name).toBe(true);
      expect(value.trim(), name).not.toBe('');
    }
  });

  it('exposes the root/slot attributes the Inspector renders', () => {
    expect(INSPECTOR_ROOT_ATTRIBUTE).toBe('data-atlas-inspector');
    expect(INSPECTOR_SLOT_ATTRIBUTE).toBe('data-inspector-slot');
    expect(inspectorSlotAttributes('trajectory')).toEqual({ 'data-inspector-slot': 'trajectory' });
    expect(inspectorSlotAttributes('')).toEqual({});
  });

  it('declares every inline variable in theme.css as a default', () => {
    for (const name of Object.keys(inspectorCssVars())) {
      expect(CSS, name).toContain(`${name}:`);
    }
  });
});

describe('app-wide theme contract (W8-4)', () => {
  it('covers the shell, sidebar, composer, panel and message regions', () => {
    expect(APP_THEME_ATTRIBUTE).toBe('data-theme');
    expect(appThemeIds).toEqual(['light', 'aurora', 'dark', 'zai']);
    expect(globalThemeRegionIds).toEqual(['shell', 'sidebar', 'composer', 'panel', 'message']);
    for (const region of globalThemeRegionIds) {
      expect(Object.keys(globalThemeRegions[region]).length).toBeGreaterThan(3);
    }
  });

  it('routes every region value through a global CSS custom property', () => {
    for (const region of globalThemeRegionIds) {
      for (const [name, value] of Object.entries(globalThemeRegions[region])) {
        expect(value, `${region}.${name}`).toMatch(/^var\(--[a-z0-9-]+\)$/);
      }
    }
  });

  it('declares every referenced variable in all three built-in theme blocks', () => {
    const variables = globalThemeVariables();
    expect(new Set(variables).size).toBe(variables.length);
    for (const [theme, block] of Object.entries(THEME_BLOCKS)) {
      for (const variable of variables) {
        expect(block, `${theme} ${variable}`).toContain(`${variable}:`);
      }
    }
  });

  it('resolves region variables without duplicates or inspector-only leakage', () => {
    expect(globalThemeVariables('composer')).toContain('--user-bubble');
    expect(globalThemeVariables('panel')).toContain('--card-bg');
    expect(globalThemeVariables('shell')).toContain('--sheet-bg');
    for (const variable of globalThemeVariables()) {
      expect(variable.startsWith('--inspector-')).toBe(false);
    }
  });

  it('switches the html data-theme attribute ids used by the stylesheet', () => {
    for (const theme of appThemeIds) {
      const selector = theme === 'light' ? '[data-theme=light]' : `[data-theme=${theme}]`;
      expect(APP_CSS).toContain(selector);
      expect(THEME_BLOCKS[theme]).toContain('--sheet-bg:');
    }
  });
});