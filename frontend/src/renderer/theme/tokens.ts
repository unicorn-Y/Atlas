/**
 * Inspector design tokens (W7-3).
 *
 * One typed source for the value vocabulary shared by the Inspector tabs
 * (statistics, approval audit, trajectory, plan/goal, file preview). Values
 * are CSS custom properties defined by `theme.css` and by the app's root
 * tokens in `styles/app.css`; nothing here hard-codes a colour that would
 * drift from the active theme.
 */

export const INSPECTOR_ROOT_ATTRIBUTE = 'data-atlas-inspector';
export const INSPECTOR_SLOT_ATTRIBUTE = 'data-inspector-slot';
export const APP_THEME_ATTRIBUTE = 'data-theme';
export const appThemeIds = ['light', 'aurora', 'dark', 'zai'] as const;
export type AppThemeId = (typeof appThemeIds)[number];

/**
 * Wave 8 (W8-4): the app-wide theme contract, not just the Inspector's five
 * slots. Every region below resolves through the root variables declared for
 * `:root` / `[data-theme=light]` / `[data-theme=aurora]` / `[data-theme=dark]` / `[data-theme=zai]`
 * in `styles/app.css`, so switching the `<html data-theme>` attribute restyles
 * the shell, sidebar, composer, panels and message timeline together. Nothing
 * here introduces a region-local colour: a value is always `var(--…)`.
 */
export const globalThemeRegions = {
  shell: {
    background: 'var(--bg)',
    desk: 'var(--desk)',
    sheet: 'var(--sheet-bg)',
    sheetSolid: 'var(--sheet-solid)',
    rail: 'var(--rail-bg)',
    shadow: 'var(--shadow-sheet)',
  },
  sidebar: {
    background: 'var(--rail-bg)',
    foreground: 'var(--fg-2)',
    muted: 'var(--fg-3)',
    hover: 'var(--hover)',
    selected: 'var(--selected)',
    line: 'var(--line)',
  },
  composer: {
    background: 'var(--raised-bg)',
    surface: 'var(--sheet-solid)',
    userBubble: 'var(--user-bubble)',
    userBubbleFg: 'var(--user-bubble-fg)',
    code: 'var(--code-bg)',
    primary: 'var(--primary-bg)',
    onPrimary: 'var(--on-primary)',
    overlay: 'var(--overlay)',
    shadow: 'var(--shadow-pop)',
  },
  panel: {
    background: 'var(--panel-bg)',
    card: 'var(--card-bg)',
    cardRing: 'var(--card-ring)',
    shadow: 'var(--shadow-raised)',
    info: 'var(--info)',
    infoSoft: 'var(--info-soft)',
    ok: 'var(--ok)',
    okSoft: 'var(--ok-soft)',
    warn: 'var(--warn)',
    warnSoft: 'var(--warn-soft)',
    danger: 'var(--danger)',
    dangerSoft: 'var(--danger-soft)',
  },
  message: {
    foreground: 'var(--fg)',
    secondary: 'var(--fg-2)',
    tertiary: 'var(--fg-3)',
    userBubble: 'var(--user-bubble)',
    userBubbleFg: 'var(--user-bubble-fg)',
    code: 'var(--code-bg)',
    line: 'var(--line)',
  },
} as const;

export type GlobalThemeRegion = keyof typeof globalThemeRegions;

export const globalThemeRegionIds = Object.keys(globalThemeRegions) as GlobalThemeRegion[];

/** Unique CSS custom properties referenced by one region or the whole app. */
export function globalThemeVariables(region?: GlobalThemeRegion): string[] {
  const values = region
    ? Object.values(globalThemeRegions[region] ?? {})
    : globalThemeRegionIds.flatMap((id) => Object.values(globalThemeRegions[id]));
  const names = values
    .map((value) => /^var\((--[a-z0-9-]+)\)$/.exec(value)?.[1])
    .filter((name): name is string => Boolean(name));
  return [...new Set(names)];
}

export const inspectorTokens = {
  color: {
    surface: 'var(--bg)',
    card: 'var(--card-bg)',
    sunken: 'var(--sunken)',
    hover: 'var(--hover)',
    line: 'var(--line)',
    lineStrong: 'var(--line-strong)',
    fg: 'var(--fg)',
    fg2: 'var(--fg-2)',
    fg3: 'var(--fg-3)',
    brand: 'var(--brand)',
    brandSoft: 'var(--brand-soft)',
    ok: 'var(--ok)',
    okSoft: 'var(--ok-soft)',
    warn: 'var(--warn)',
    warnSoft: 'var(--warn-soft)',
    danger: 'var(--danger)',
    dangerSoft: 'var(--danger-soft)',
    info: 'var(--info)',
    infoSoft: 'var(--info-soft)',
  },
  space: {
    xs: '4px',
    sm: '6px',
    md: '10px',
    lg: '16px',
    xl: '20px',
  },
  radius: {
    sm: 'var(--atlas-radius-sm)',
    md: 'var(--atlas-radius-md)',
    lg: 'var(--atlas-radius-lg)',
    xl: 'var(--atlas-radius-xl)',
  },
  type: {
    title: '13px',
    body: '12.5px',
    meta: '11.5px',
    mono: '11.5px',
  },
  tone: {
    idle: 'var(--fg-3)',
    running: 'var(--brand)',
    ok: 'var(--ok)',
    failed: 'var(--danger)',
    cancelled: 'var(--fg-3)',
    info: 'var(--info)',
  },
} as const;

export type InspectorSlotId = 'stats' | 'approvals' | 'trajectory' | 'goals' | 'preview';

export interface InspectorSlotTheme {
  /** Accent used by the tab header and its progress bars. */
  accent: string;
  /** Surface behind cards in this tab. */
  surface: string;
  /** The `--inspector-accent` value theme.css declares for this slot. */
  cssAccent: string;
}

/** The five slots W7-3 converges under one registry + token vocabulary. */
export const inspectorSlotThemes: Record<InspectorSlotId, InspectorSlotTheme> = {
  stats: { accent: 'var(--brand)', surface: 'var(--card-bg)', cssAccent: 'var(--brand)' },
  approvals: { accent: 'var(--warn)', surface: 'var(--card-bg)', cssAccent: 'var(--warn)' },
  trajectory: { accent: 'var(--info)', surface: 'var(--card-bg)', cssAccent: 'var(--info)' },
  goals: { accent: 'var(--ok)', surface: 'var(--card-bg)', cssAccent: 'var(--ok)' },
  preview: { accent: 'var(--fg-2)', surface: 'var(--card-bg)', cssAccent: 'var(--fg-2)' },
};

export const inspectorSlotIds = Object.keys(inspectorSlotThemes) as InspectorSlotId[];

export function isInspectorSlot(id: string): id is InspectorSlotId {
  return Object.prototype.hasOwnProperty.call(inspectorSlotThemes, id);
}

/**
 * Inline variables for the Inspector root. The CSS file carries the same
 * defaults; the inline copy wins so a host that never loads the stylesheet
 * still gets a coherent panel.
 */
export function inspectorCssVars(slot?: string): Record<string, string> {
  const theme = slot && isInspectorSlot(slot) ? inspectorSlotThemes[slot] : undefined;
  return {
    '--inspector-surface': inspectorTokens.color.surface,
    '--inspector-card': inspectorTokens.color.card,
    '--inspector-sunken': inspectorTokens.color.sunken,
    '--inspector-line': inspectorTokens.color.line,
    '--inspector-line-strong': inspectorTokens.color.lineStrong,
    '--inspector-fg': inspectorTokens.color.fg,
    '--inspector-fg-2': inspectorTokens.color.fg2,
    '--inspector-fg-3': inspectorTokens.color.fg3,
    '--inspector-brand': inspectorTokens.color.brand,
    '--inspector-brand-soft': inspectorTokens.color.brandSoft,
    '--inspector-ok': inspectorTokens.color.ok,
    '--inspector-ok-soft': inspectorTokens.color.okSoft,
    '--inspector-warn': inspectorTokens.color.warn,
    '--inspector-warn-soft': inspectorTokens.color.warnSoft,
    '--inspector-danger': inspectorTokens.color.danger,
    '--inspector-danger-soft': inspectorTokens.color.dangerSoft,
    '--inspector-info': inspectorTokens.color.info,
    '--inspector-info-soft': inspectorTokens.color.infoSoft,
    '--inspector-radius': inspectorTokens.radius.xl,
    '--inspector-gap': inspectorTokens.space.md,
    '--inspector-title-size': inspectorTokens.type.title,
    '--inspector-body-size': inspectorTokens.type.body,
    '--inspector-meta-size': inspectorTokens.type.meta,
    '--inspector-accent': theme?.cssAccent ?? inspectorTokens.color.brand,
    '--inspector-slot-surface': theme?.surface ?? inspectorTokens.color.card,
  };
}

/** Slot attribute value for a tab; unknown/extension tabs keep the base theme. */
export function inspectorSlotAttributes(slot?: string): Record<string, string> {
  return slot ? { [INSPECTOR_SLOT_ATTRIBUTE]: slot } : {};
}