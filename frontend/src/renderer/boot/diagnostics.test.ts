// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { removeBootDiagnostics, showBootDiagnostics } from './diagnostics';
import type { BootErrorInfo } from './runtime';

const error: BootErrorInfo = {
  code: 'DUPLICATE_ENTRY_ID',
  message: '条目 id 重复：<img src=x onerror=alert(1)>',
  path: '$.entries[1].id',
  hint: '每个条目 id 只能出现一次。',
  recoverable: true,
};

beforeEach(() => {
  document.body.innerHTML = '<div id="root"></div>';
  document.documentElement.dataset.atlasBoot = '';
  delete document.documentElement.dataset.atlasBootError;
});

describe('showBootDiagnostics', () => {
  it('renders the stable error contract without executing manifest text', () => {
    const panel = showBootDiagnostics(document, error);

    expect(panel.getAttribute('data-atlas-boot-diagnostics')).toBe('');
    expect(panel.getAttribute('data-atlas-boot-error')).toBe('DUPLICATE_ENTRY_ID');
    expect(panel.getAttribute('role')).toBe('dialog');
    expect(panel.getAttribute('aria-modal')).toBe('true');
    expect(panel.textContent).toContain('DUPLICATE_ENTRY_ID');
    expect(panel.textContent).toContain('$.entries[1].id');
    expect(panel.textContent).toContain('每个条目 id 只能出现一次。');
    expect(panel.querySelector('img')).toBeNull();
    expect(document.documentElement.dataset.atlasBoot).toBe('failed');
    expect(document.documentElement.dataset.atlasBootError).toBe('DUPLICATE_ENTRY_ID');
    expect(panel.querySelector('[data-atlas-boot-retry]')).not.toBeNull();
    expect(panel.querySelector('[data-atlas-boot-fallback]')).not.toBeNull();
  });

  it('falls back to the legacy startup exactly once through the visible button', () => {
    const onLegacyFallback = vi.fn();
    const onRetry = vi.fn();
    showBootDiagnostics(document, error, { onLegacyFallback, onRetry });

    (document.querySelector('[data-atlas-boot-fallback]') as HTMLButtonElement).click();

    expect(onLegacyFallback).toHaveBeenCalledTimes(1);
    expect(onRetry).not.toHaveBeenCalled();
    expect(document.querySelector('[data-atlas-boot-diagnostics]')).toBeNull();
    expect(document.documentElement.dataset.atlasBoot).toBe('legacy');
    expect(document.documentElement.dataset.atlasBootFallback).toBe('manifest-error');
  });

  it('invokes the retry action from its button', () => {
    const onRetry = vi.fn();
    showBootDiagnostics(document, error, { onRetry });
    (document.querySelector('[data-atlas-boot-retry]') as HTMLButtonElement).click();
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(document.querySelector('[data-atlas-boot-diagnostics]')).not.toBeNull();
  });

  it('replaces a previous diagnostic instead of stacking panels', () => {
    showBootDiagnostics(document, error);
    showBootDiagnostics(document, { ...error, code: 'MISSING_LOCAL_MODULE' });
    expect(document.querySelectorAll('[data-atlas-boot-diagnostics]')).toHaveLength(1);
    expect(document.querySelector('[data-atlas-boot-diagnostics]')?.getAttribute('data-atlas-boot-error'))
      .toBe('MISSING_LOCAL_MODULE');
  });

  it('removes the panel without touching the application root', () => {
    showBootDiagnostics(document, error);
    removeBootDiagnostics(document);
    expect(document.querySelector('[data-atlas-boot-diagnostics]')).toBeNull();
    expect(document.getElementById('root')).not.toBeNull();
  });
});