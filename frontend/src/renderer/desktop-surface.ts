import { applyStoredTheme, initialTheme } from './shell/themes';
import './styles/app.css';
import './desktop-surface.css';

export type DesktopPreferenceListener = (key: string) => void;
const PREFERENCE_PREFIX = 'atlas.preference.';
const preferenceListeners = new Set<DesktopPreferenceListener>();

function notifyPreference(key: string): void {
  if (!key.startsWith(PREFERENCE_PREFIX)) return;
  for (const listener of preferenceListeners) listener(key);
}

/** Subscribe to preference keys changed by another desktop window. */
export function subscribeDesktopPreferences(listener: DesktopPreferenceListener): () => void {
  preferenceListeners.add(listener);
  return () => preferenceListeners.delete(listener);
}

/** Compare-and-set a full `atlas.preference.*` localStorage key and broadcast it. */
export function publishDesktopPreference(key: string, base: string | null, value: string): boolean {
  if (!key.startsWith(PREFERENCE_PREFIX) || typeof window === 'undefined') return false;
  try {
    if (window.localStorage.getItem(key) !== base) return false;
    window.localStorage.setItem(key, value);
    return true;
  } catch { return false; }
}

const systemTheme = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-color-scheme: dark)') : null;
const syncTheme = () => { applyStoredTheme(initialTheme()); };
if (typeof window !== 'undefined') {
  syncTheme();
  window.addEventListener('storage', (event) => {
    if (event.key === null || event.key.startsWith(PREFERENCE_PREFIX)) {
      syncTheme();
      if (event.key) notifyPreference(event.key);
    }
  });
  systemTheme?.addEventListener('change', syncTheme);
}
