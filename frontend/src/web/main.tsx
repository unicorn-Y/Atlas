/**
 * Web entry for `atlas web`: the regular Atlas renderer plus the browser bridge.
 *
 * This file intentionally does not use the Electron boot manifest.  `atlas web`
 * serves a Vite build from an HTTP origin, so the legacy direct mount is the
 * correct path.  Two pieces must happen before the renderer modules load:
 *
 * 1. `window.atlasDesktop` must exist, because the zustand store reads
 *    `window.atlasDesktop?.apiBaseUrl` at module-evaluation time and builds its
 *    BackendAdapter from it.
 * 2. `--workspace` must be written to the draft-workspace localStorage key for
 *    the same reason (the store's initial state reads it at import).
 */

import React from 'react';
import ReactDOM from 'react-dom/client';
import '@fontsource/noto-serif-sc/400.css';
import '@fontsource/noto-serif-sc/600.css';
import '@fontsource/noto-serif-sc/700.css';
import '../renderer/ui/inputModality';
import '../renderer/styles/app.css';
import {
  applyWebConfig, installBrowserBridge, installWebRuntime, readWebConfig,
  WEB_NOTICE_EVENT, type WebNoticeDetail,
} from './browserBridge';

applyWebConfig(readWebConfig());
installBrowserBridge();
installNoticeHost();
// Wires service worker, page-scoped shortcuts, visibility, unload guard and the
// one-time notification permission prompt.  Toast host must exist first.
installWebRuntime();

function installNoticeHost(): void {
  if (typeof document === 'undefined') return;
  const host = document.createElement('div');
  host.id = 'atlas-web-notices';
  Object.assign(host.style, {
    position: 'fixed', left: '50%', bottom: '24px', transform: 'translateX(-50%)',
    zIndex: '2147483000', display: 'flex', flexDirection: 'column', gap: '8px',
    alignItems: 'center', pointerEvents: 'none', maxWidth: 'min(560px, calc(100vw - 32px))',
  });
  const attach = () => document.body.append(host);
  if (document.body) attach();
  else window.addEventListener('DOMContentLoaded', attach, { once: true });

  window.addEventListener(WEB_NOTICE_EVENT, (event) => {
    const detail = (event as CustomEvent<WebNoticeDetail>).detail;
    if (!detail?.message) return;
    const toast = document.createElement('div');
    toast.setAttribute('role', detail.variant === 'warning' ? 'alert' : 'status');
    toast.setAttribute('aria-live', detail.variant === 'warning' ? 'assertive' : 'polite');
    Object.assign(toast.style, {
      pointerEvents: 'auto', padding: '10px 14px', borderRadius: '10px',
      background: '#1b2331', color: '#f4f4f5', border: `1px solid ${detail.variant === 'warning' ? '#b45309' : '#3a465a'}`,
      fontSize: '13px', lineHeight: '1.5', boxShadow: '0 10px 30px rgb(0 0 0 / 35%)',
      overflowWrap: 'anywhere', display: 'flex', gap: '10px', alignItems: 'center',
    });
    const text = document.createElement('span');
    text.textContent = detail.message;
    text.style.minWidth = '0';
    toast.append(text);
    if (detail.action) {
      const action = detail.action;
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = action.label;
      Object.assign(button.style, {
        flex: 'none', border: '1px solid #5a6b85', background: '#2a3545', color: '#f4f4f5',
        borderRadius: '7px', padding: '4px 9px', fontSize: '12px', cursor: 'pointer',
      });
      button.addEventListener('click', () => {
        if (action.href && /^https?:\/\//i.test(action.href)) {
          window.open(action.href, '_blank', 'noopener,noreferrer');
        }
        action.onClick?.();
        toast.remove();
      });
      toast.append(button);
    }
    host.append(toast);
    while (host.childElementCount > 3) host.firstElementChild?.remove();
    const duration = detail.durationMs ?? 7000;
    if (duration > 0) window.setTimeout(() => toast.remove(), duration);
  });
}

function showBootFailure(error: unknown): void {
  const root = document.getElementById('root');
  const message = error instanceof Error ? `${error.name}: ${error.message}` : String(error);
  // eslint-disable-next-line no-console
  console.error('[atlas-web] renderer failed to mount', error);
  if (!root) return;
  root.textContent = `Atlas Web 启动失败：${message}`;
  Object.assign(root.style, {
    font: '15px system-ui, Segoe UI, sans-serif', color: '#b42318', padding: '32px',
    whiteSpace: 'pre-wrap',
  });
}

async function mount(): Promise<void> {
  // Dynamic imports are load-bearing: the store module snapshots the bridge and
  // the draft workspace at import time.
  const [{ default: App }, { ShortcutReferenceHost }, { KeybindingsProvider }] = await Promise.all([
    import('../renderer/App'),
    import('../renderer/shortcuts/ShortcutReferenceHost'),
    import('../renderer/shortcuts/useKeybindings'),
  ]);
  const root = document.getElementById('root');
  if (!root) throw new Error('缺少 #root 容器');
  ReactDOM.createRoot(root).render(
    <React.StrictMode>
      <KeybindingsProvider>
        <App />
        <ShortcutReferenceHost />
      </KeybindingsProvider>
    </React.StrictMode>,
  );
}

void mount().catch(showBootFailure);