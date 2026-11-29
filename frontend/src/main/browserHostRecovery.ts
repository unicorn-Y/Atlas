/**
 * Durable browser tab shells for the main-process host.
 *
 * Only URL/title/active are stored. Cookies, page state and any renderer data stay
 * in the persistent Chromium partition; a restored shell lazily rebuilds its view.
 * The store is deliberately small and fail-open: a corrupt or unwritable file must
 * never block browser startup.
 */
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import type { BrowserHostShell } from './browserHost.js';

export const MAX_BROWSER_HOST_SHELLS = 32;

function isHttpUrl(value: unknown): value is string {
  if (typeof value !== 'string' || !value || value.length > 4096) return false;
  try {
    const parsed = new URL(value);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function sanitize(value: unknown): BrowserHostShell | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const shell = value as Record<string, unknown>;
  if (!isHttpUrl(shell.url)) return null;
  return {
    url: shell.url,
    ...(typeof shell.title === 'string' && shell.title ? { title: shell.title.slice(0, 300) } : {}),
    ...(shell.active === true ? { active: true } : {}),
  };
}

/** Read saved shells; missing/corrupt files yield an empty list, never an exception. */
export function loadBrowserHostShells(filePath: string): BrowserHostShell[] {
  if (!filePath) return [];
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf8')) as unknown;
    const raw = Array.isArray(parsed)
      ? parsed
      : parsed && typeof parsed === 'object' && Array.isArray((parsed as Record<string, unknown>).tabs)
        ? (parsed as Record<string, unknown>).tabs as unknown[]
        : [];
    const shells = raw
      .map(sanitize)
      .filter((shell): shell is BrowserHostShell => shell !== null)
      .slice(0, MAX_BROWSER_HOST_SHELLS);
    // More than one "active" entry is ambiguous; keep the first.
    let activeSeen = false;
    return shells.map((shell) => {
      if (shell.active && !activeSeen) { activeSeen = true; return shell; }
      const { active: _active, ...rest } = shell;
      return rest;
    });
  } catch {
    return [];
  }
}

/** Atomically save shells; a failure is ignored because recovery is best effort. */
export function saveBrowserHostShells(filePath: string, shells: readonly BrowserHostShell[]): void {
  if (!filePath) return;
  const clean = shells
    .map(sanitize)
    .filter((shell): shell is BrowserHostShell => shell !== null)
    .slice(0, MAX_BROWSER_HOST_SHELLS);
  try {
    mkdirSync(dirname(filePath), { recursive: true });
    const tempPath = `${filePath}.${process.pid}.tmp`;
    writeFileSync(tempPath, JSON.stringify(clean), 'utf8');
    renameSync(tempPath, filePath);
  } catch {
    /* a read-only profile must not break the browser */
  }
}
