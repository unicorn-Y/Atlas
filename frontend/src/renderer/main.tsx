import React from 'react';
import ReactDOM from 'react-dom/client';
import '@fontsource/noto-serif-sc/400.css';
import '@fontsource/noto-serif-sc/600.css';
import '@fontsource/noto-serif-sc/700.css';
import './ui/inputModality';
import App from './App';
import { ShortcutReferenceHost } from './shortcuts/ShortcutReferenceHost';
import { KeybindingsProvider } from './shortcuts/useKeybindings';
import { useAtlasStore } from './store/useAtlasStore';
import './styles/app.css';

// Dev-only handle for inspecting app state from the devtools console.
if (import.meta.env.DEV) (window as unknown as { __atlas: typeof useAtlasStore }).__atlas = useAtlasStore;

// T6-11: the shortcut reference is mounted beside App (not inside it) so the
// global primary+/ entry exists without touching App.tsx / the T6-10 slots
// entry. KeybindingsProvider gives Settings → 快捷键 and the reference overlay
// one shared KeybindingsSync, so both surfaces edit the same file revision.
ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode><KeybindingsProvider><App /><ShortcutReferenceHost /></KeybindingsProvider></React.StrictMode>,
);
