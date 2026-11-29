/**
 * Recoverable startup diagnostics for the manifest-driven renderer entry.
 *
 * A corrupt manifest, an unknown module id or a missing local asset must not
 * leave a blank window: the panel names the stable error code and offers
 * "reload" plus "continue in compatibility mode" (the pre-manifest legacy
 * startup). Everything is built with textContent; manifest strings are never
 * interpreted as HTML.
 */

import type { BootErrorInfo } from './runtime';
import { t } from '../services/i18n';

export const BOOT_DIAGNOSTICS_ATTR = 'data-atlas-boot-diagnostics';
export const BOOT_FAILURE_STORAGE_KEY = 'atlas.boot.failure';

/** Stable id the user can quote; generated once per failed boot. */
export function bootDiagnosticId(now = Date.now(), random = Math.random): string {
  const stamp = new Date(now).toISOString().replace(/[-:TZ.]/g, '').slice(0, 14);
  const suffix = Math.floor(random() * 0x100000000).toString(16).padStart(8, '0').slice(0, 8);
  return `boot-${stamp}-${suffix}`;
}

function rememberFailure(payload: Record<string, unknown>): void {
  try {
    globalThis.localStorage?.setItem(BOOT_FAILURE_STORAGE_KEY, JSON.stringify(payload));
  } catch { /* storage may be unavailable (private mode / sandbox) */ }
  try {
    const desktop = (globalThis as unknown as { atlasDesktop?: { apiBaseUrl?: string } }).atlasDesktop;
    const base = desktop?.apiBaseUrl || (typeof location !== 'undefined' ? location.origin : '');
    if (!base) return;
    void fetch(`${base}/api/diagnostics/startup-failure`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true,
    }).catch(() => undefined);
  } catch { /* recording must never hide the diagnostic panel */ }
}

const title = () => t('Atlas 启动清单异常');

export interface BootDiagnosticActions {
  onRetry?: () => void;
  onLegacyFallback?: () => void;
}

function appendText<K extends keyof HTMLElementTagNameMap>(
  document: Document,
  parent: HTMLElement,
  tag: K,
  text: string,
  style: string,
): HTMLElementTagNameMap[K] {
  const element = document.createElement(tag);
  element.textContent = text;
  element.style.cssText = style;
  parent.append(element);
  return element;
}

export function removeBootDiagnostics(document: Document): void {
  for (const existing of Array.from(document.querySelectorAll(`[${BOOT_DIAGNOSTICS_ATTR}]`))) existing.remove();
}

/**
 * Renders the recoverable diagnostic. Returns the panel element so callers and
 * tests can assert on it without re-querying.
 */
export function showBootDiagnostics(
  document: Document,
  error: BootErrorInfo,
  actions: BootDiagnosticActions = {},
): HTMLElement {
  removeBootDiagnostics(document);
  const panel = document.createElement('div');
  panel.setAttribute(BOOT_DIAGNOSTICS_ATTR, '');
  panel.setAttribute('data-atlas-boot-error', error.code);
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-modal', 'true');
  panel.setAttribute('aria-label', title());
  panel.style.cssText = [
    'position:fixed', 'inset:0', 'z-index:2147483647', 'display:flex',
    'align-items:center', 'justify-content:center', 'padding:24px',
    'background:rgba(17,24,39,0.55)', 'font-family:system-ui,-apple-system,"Segoe UI",sans-serif',
  ].join(';');

  const card = document.createElement('section');
  card.style.cssText = [
    'width:min(680px,100%)', 'max-height:90vh', 'overflow:auto', 'box-sizing:border-box',
    'border:1px solid #d9d5cb', 'border-radius:14px', 'background:#fbfaf7', 'color:#1b2232',
    'box-shadow:0 24px 64px rgba(15,23,42,0.35)', 'padding:24px 26px',
  ].join(';');
  panel.append(card);

  appendText(document, card, 'h1', title(), 'margin:0;font-size:20px;line-height:1.3;');
  appendText(
    document,
    card,
    'p',
    '应用没有按受信启动清单完成装配。可以重新加载，或以兼容模式继续（跳过清单阶段，使用等效的旧启动路径）。',
    'margin:10px 0 18px;font-size:14px;line-height:1.6;color:#3f4657;',
  );

  const diagnosticId = bootDiagnosticId();
  panel.setAttribute('data-atlas-boot-diagnostic-id', diagnosticId);
  const idRow = document.createElement('p');
  idRow.style.cssText = 'margin:0 0 10px;font-size:13px;color:#6b7280;';
  idRow.append(document.createTextNode('诊断 ID：'));
  const idCode = document.createElement('code');
  idCode.textContent = diagnosticId;
  idCode.setAttribute('data-atlas-boot-diagnostic-id-value', '');
  idCode.style.cssText = 'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#1b2232;font-size:13px;';
  idRow.append(idCode);
  card.append(idRow);

  const codeRow = document.createElement('p');
  codeRow.style.cssText = 'margin:0 0 6px;font-size:13px;color:#6b7280;';
  codeRow.append(document.createTextNode('错误码：'));
  const code = document.createElement('code');
  code.textContent = error.code;
  code.setAttribute('data-atlas-boot-error-code', '');
  code.style.cssText = 'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#9a3412;font-size:13px;';
  codeRow.append(code);
  const pathText = typeof error.path === 'string' && error.path !== '' ? ` · 位置：${error.path}` : '';
  if (pathText) codeRow.append(document.createTextNode(pathText));
  card.append(codeRow);

  appendText(document, card, 'p', error.message, 'margin:0 0 10px;font-size:14px;line-height:1.65;white-space:pre-wrap;word-break:break-word;');
  if (error.hint) {
    appendText(document, card, 'p', error.hint, 'margin:0 0 18px;font-size:13px;line-height:1.6;color:#4b5563;');
  }

  const payload = {
    id: diagnosticId,
    code: error.code,
    message: error.message,
    path: error.path ?? '',
    hint: error.hint ?? '',
    occurred_at: new Date().toISOString(),
    source: 'renderer-boot',
    app: {
      platform: typeof navigator !== 'undefined' ? navigator.platform : '',
      user_agent: typeof navigator !== 'undefined' ? navigator.userAgent.slice(0, 160) : '',
      app_version: 'renderer',
    },
  };
  rememberFailure(payload);

  const actionsRow = document.createElement('div');
  actionsRow.style.cssText = 'display:flex;gap:10px;flex-wrap:wrap;margin-top:18px;';
  const copy = document.createElement('button');
  copy.type = 'button';
  copy.textContent = '复制诊断信息';
  copy.setAttribute('data-atlas-boot-copy', '');
  copy.style.cssText = 'padding:9px 16px;border-radius:9px;border:1px solid #c9c3b6;background:#fff;color:#1b2232;font-size:14px;cursor:pointer;';
  copy.addEventListener('click', () => {
    try {
      void navigator.clipboard?.writeText(JSON.stringify(payload, null, 2));
      copy.textContent = '已复制';
    } catch {
      copy.textContent = '复制失败';
    }
  });
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.textContent = '重新加载';
  retry.setAttribute('data-atlas-boot-retry', '');
  retry.style.cssText = 'padding:9px 16px;border-radius:9px;border:1px solid #c9c3b6;background:#fff;color:#1b2232;font-size:14px;cursor:pointer;';
  retry.addEventListener('click', () => actions.onRetry?.());
  const fallback = document.createElement('button');
  fallback.type = 'button';
  fallback.textContent = '以兼容模式继续';
  fallback.setAttribute('data-atlas-boot-fallback', '');
  fallback.style.cssText = 'padding:9px 16px;border-radius:9px;border:1px solid #1b2232;background:#1b2232;color:#fff;font-size:14px;cursor:pointer;';
  fallback.addEventListener('click', () => {
    removeBootDiagnostics(document);
    if (document.documentElement) {
      document.documentElement.dataset.atlasBoot = 'legacy';
      document.documentElement.dataset.atlasBootFallback = 'manifest-error';
    }
    actions.onLegacyFallback?.();
  });
  actionsRow.append(copy, retry, fallback);
  card.append(actionsRow);

  document.body.append(panel);
  if (document.documentElement) {
    document.documentElement.dataset.atlasBoot = 'failed';
    document.documentElement.dataset.atlasBootError = error.code;
    document.documentElement.dataset.atlasBootDiagnosticId = diagnosticId;
  }
  return panel;
}