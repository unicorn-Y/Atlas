import { realpathSync } from 'node:fs';
import path from 'node:path';

const RUNNABLE = /\.(exe|com|bat|cmd|ps1|psm1|vbs|vbe|js|jse|wsf|wsh|msi|msp|scr|lnk|url|hta|cpl|jar|reg|appref-ms|py|pyw|sh|chm|iso|img|msix|appx|scf|inf|library-ms)$/i;

export type RunnablePathOptions = {
  platform?: NodeJS.Platform;
  realpath?: (targetPath: string) => string;
};

function normalizedCandidate(value: string, platform: NodeJS.Platform): string {
  let candidate = value.normalize('NFKC');
  if (platform === 'win32') {
    candidate = candidate.replace(/[\\/]+/g, path.win32.sep);
    const parts = candidate.split(path.win32.sep).map((part) => part.replace(/[ .]+$/g, ''));
    candidate = parts.join(path.win32.sep);
    const basename = path.win32.basename(candidate).replace(/:(?!$).*/, '');
    candidate = path.win32.join(path.win32.dirname(candidate), basename);
  } else {
    candidate = path.posix.normalize(candidate);
  }
  return candidate;
}

/** Detect paths Windows (or the host file manager) could execute after path resolution. */
export function isRunnablePath(targetPath: string, options: RunnablePathOptions = {}): boolean {
  const platform = options.platform ?? process.platform;
  const realpath = options.realpath ?? ((value: string) => realpathSync.native(value));
  const candidates = [targetPath];
  try { candidates.push(realpath(targetPath)); } catch { /* Missing paths are still checked lexically. */ }
  return candidates.some((candidate) => RUNNABLE.test(normalizedCandidate(candidate, platform)));
}
