/**
 * Clipboard and small display helpers shared by primitives. `writeClipboard`
 * falls back to the legacy execCommand path because the Electron renderer can
 * lose the async Clipboard API permission in sandboxed preview surfaces.
 */

import { useCallback, useEffect, useState } from 'react';

export type ClipboardCopyState = 'idle' | 'copied' | 'failed';

/** Write text, preferring the async API and falling back to a hidden textarea. */
export async function writeClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to the selection-based path.
  }
  if (typeof document === 'undefined') return false;
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.append(area);
    area.select();
    const copied = document.execCommand('copy');
    area.remove();
    return copied;
  } catch {
    return false;
  }
}

/**
 * Clipboard action state for a button: `copy(text)` reports success/failure and
 * resets to idle after `resetMs`. DSH's `useClipboardCopy`.
 */
export function useClipboardCopy(resetMs = 1200): {
  state: ClipboardCopyState;
  copy: (text: string) => Promise<boolean>;
} {
  const [state, setState] = useState<ClipboardCopyState>('idle');
  useEffect(() => {
    if (state === 'idle') return;
    const timer = window.setTimeout(() => setState('idle'), resetMs);
    return () => window.clearTimeout(timer);
  }, [resetMs, state]);
  const copy = useCallback(async (text: string) => {
    const ok = await writeClipboard(text);
    setState(ok ? 'copied' : 'failed');
    return ok;
  }, []);
  return { state, copy };
}

/** Human-readable byte size; DSH's `fileSizeText`. */
export function fileSizeText(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 10 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
}