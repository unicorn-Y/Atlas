import { useEffect, useState } from 'react';
import { observeLocalizedCopy, readLocale } from '../i18n';

/** Give an unmigrated surface its own locale subscription and cleanup boundary. */
export function useLegacyLocaleSurface<Element extends HTMLElement>() {
  const [surface, setSurface] = useState<Element | null>(null);
  useEffect(() => {
    if (surface) return observeLocalizedCopy(surface, readLocale());
  }, [surface]);
  return setSurface;
}
