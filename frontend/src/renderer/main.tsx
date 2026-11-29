import React from 'react';
import ReactDOM from 'react-dom/client';
import '@fontsource/noto-serif-sc/400.css';
import '@fontsource/noto-serif-sc/600.css';
import '@fontsource/noto-serif-sc/700.css';
import './ui/inputModality';
import App from './App';
import { ShortcutReferenceHost } from './shortcuts/ShortcutReferenceHost';
import { KeybindingsProvider } from './shortcuts/useKeybindings';
import { showBootDiagnostics } from './boot/diagnostics';
import { BOOT_MANIFEST_GLOBAL, resolveBootMode } from './boot/entry';
import { LOCAL_BOOT_MODULES } from './boot/localModules';
import { runBootManifest } from './boot/runtime';
import { useAtlasStore } from './store/useAtlasStore';
import { installRendererLogging, rendererLogger } from './services/logger';
import './styles/app.css';

// Start the persistent renderer log before the boot manifest runs, so a boot
// failure is captured in memory (and posted to renderer.log when reachable).
installRendererLogging();
rendererLogger().log('info', 'renderer.boot.start', {
  mode: typeof window !== 'undefined' ? window.location.protocol : '',
});

// Dev-only handle for inspecting app state from the devtools console.
if (import.meta.env.DEV) (window as unknown as { __atlas: typeof useAtlasStore }).__atlas = useAtlasStore;

// T6-11: the shortcut reference is mounted beside App so Settings → 快捷键 and
// the global reference overlay share one KeybindingsSync and edit the same file
// revision. The providers wrap App inside the single mount path below, so the
// T6-16 boot manifest still owns renderer startup.
function mountApp(): void {
  ReactDOM.createRoot(document.getElementById('root')!).render(
    <React.StrictMode><KeybindingsProvider><App /><ShortcutReferenceHost /></KeybindingsProvider></React.StrictMode>,
  );
}

function markLegacy(reason: string): void {
  document.documentElement.dataset.atlasBoot = 'legacy';
  document.documentElement.dataset.atlasBootLegacy = reason;
}

// B-F03-RENDER-08: production builds inject a generated trusted manifest into
// index.html; the normal entry then assembles bootstrap → application modules.
// Vite dev and older releases have no manifest injection, so the original
// direct mount stays available.
const mode = resolveBootMode({
  manifest: (window as unknown as Record<string, unknown>)[BOOT_MANIFEST_GLOBAL],
  search: window.location.search,
});

if (mode.kind === 'legacy') {
  markLegacy(mode.reason);
  mountApp();
} else {
  void runBootManifest(mode.manifest, {
    modules: LOCAL_BOOT_MODULES,
    mount: mountApp,
    window,
    document,
  }).then((result) => {
    if (result.ok || !result.error) return;
    showBootDiagnostics(document, result.error, {
      onRetry: () => window.location.reload(),
      onLegacyFallback: () => {
        if (result.mounted) return;
        markLegacy('manifest-error-fallback');
        mountApp();
      },
    });
  });
}