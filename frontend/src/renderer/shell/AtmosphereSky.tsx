/**
 * The ambient layer behind the whole shell.
 *
 * Atlas is a tool people stare at for hours, so the sky is a low-saturation
 * environment wash, never a wallpaper: four restrained light domains that
 * cross-fade per view, plus one very light grain for paper texture. No star
 * dots and no decorative watermark — the task stays the brightest thing on
 * screen. Pure presentation: fixed, aria-hidden, pointer-events: none.
 */

export type SkyTheme = 'light' | 'aurora' | 'dark' | 'zai';
export type SkyDomain = 'dawn' | 'work' | 'warm';

const DAWN_VIEWS = new Set(['home', 'memory']);
const WARM_VIEWS = new Set(['create', 'evolution', 'annual-review']);

/** Home and memory get the soft morning sky; creation gets warm light; work views stay quiet. */
export function skyDomainForView(view: string): SkyDomain {
  if (DAWN_VIEWS.has(view)) return 'dawn';
  if (WARM_VIEWS.has(view)) return 'warm';
  return 'work';
}

export default function AtmosphereSky({ view, theme }: { view: string; theme: SkyTheme }) {
  return <div className="atlas-sky" aria-hidden="true" data-sky-domain={skyDomainForView(view)} data-sky-theme={theme}>
    <i className="sky-layer sky-dawn" />
    <i className="sky-layer sky-work" />
    <i className="sky-layer sky-warm" />
    <i className="sky-layer sky-night" />
    <i className="sky-layer sky-grain" />
  </div>;
}