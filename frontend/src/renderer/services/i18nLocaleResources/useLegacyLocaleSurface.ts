import { useCallback } from 'react';

/**
 * @deprecated Retired legacy locale surface (PACK-11 / audit 4.3).
 *
 * This hook used to install a page-wide `MutationObserver` through
 * `observeLocalizedCopy` and rewrite React-owned DOM text behind React's back.
 * That dual-writer model is gone: copy is translated at render time with
 * `t`/`tn`/`useLocaleText`, and a namespace catalog arriving lazily triggers a
 * React rerender instead of a DOM sweep.
 *
 * The hook remains as a purely structural compatibility adapter because the
 * host entry (`App.tsx`) still references it; it performs **no** subscription,
 * mutation, observer, timer, or async work. The returned ref callback is
 * stable, accepts `null`, and needs no cleanup. The integration commit should
 * delete the three host call sites and this file.
 */
export function useLegacyLocaleSurface<Element extends HTMLElement>(): (element: Element | null) => void {
  return useCallback<(element: Element | null) => void>(() => undefined, []);
}