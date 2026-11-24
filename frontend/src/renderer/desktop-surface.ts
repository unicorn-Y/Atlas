import { applyStoredTheme, initialTheme } from './shell/themes';
import './styles/app.css';
import './desktop-surface.css';

const systemTheme = matchMedia('(prefers-color-scheme: dark)');
const syncTheme = () => { applyStoredTheme(initialTheme()); };
syncTheme();
window.addEventListener('storage', (event) => {
  if (event.key === null || event.key.startsWith('atlas.preference.')) syncTheme();
});
systemTheme.addEventListener('change', syncTheme);
