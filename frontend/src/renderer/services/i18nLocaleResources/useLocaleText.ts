import { useCallback, useEffect, useSyncExternalStore } from 'react';
import {
  getLocaleCatalogRevision,
  loadLocaleNamespace,
  readLocale,
  subscribeLocaleCatalog,
  subscribeLocaleNamespace,
  subscribeLocalePreference,
  tn,
  type Locale,
  type LocaleNamespace,
} from '../i18n';

/**
 * Resolve namespaced renderer copy with source/global fallback while an optional
 * locale resource loads. React rerenders on language changes and when the exact
 * namespace is registered or its deferred loader completes.
 */
export function useLocaleText(namespace: LocaleNamespace, source: string, locale?: Locale): string {
  const getActiveLocale = useCallback(() => locale ?? readLocale(), [locale]);
  const targetLocale = useSyncExternalStore(subscribeLocalePreference, getActiveLocale, getActiveLocale);
  // A lazy catalog or a later registration can change `tn` without firing the
  // namespace's own listeners (global fallback copy); rerender on both.
  const catalogRevision = useSyncExternalStore(subscribeLocaleCatalog, getLocaleCatalogRevision, getLocaleCatalogRevision);
  useEffect(() => { void loadLocaleNamespace(namespace, targetLocale); }, [namespace, targetLocale]);
  const subscribe = useCallback((listener: () => void) => (
    subscribeLocaleNamespace(namespace, targetLocale, listener)
  ), [namespace, targetLocale]);
  const getSnapshot = useCallback(() => {
    void catalogRevision;
    return tn(namespace, source, targetLocale);
  }, [catalogRevision, namespace, source, targetLocale]);
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}
