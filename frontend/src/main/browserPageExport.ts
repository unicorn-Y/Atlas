/**
 * Browser page export (PNG / PDF) helpers.
 *
 * The Electron main process captures the page (`capturePage` / `printToPDF`)
 * and asks the user for a destination with a native save dialog.  These pure
 * helpers own the file-name policy so the IPC handler and tests agree:
 * - only plain basenames, never paths,
 * - the extension always matches the clicked format,
 * - site names are sanitised for Windows reserved characters/devices.
 */

export type BrowserExportFormat = 'png' | 'pdf';

export const BROWSER_EXPORT_LIMITS: Record<BrowserExportFormat, number> = {
  png: 25 * 1024 * 1024,
  pdf: 64 * 1024 * 1024,
};

const WINDOWS_RESERVED = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
const MAX_STEM_LENGTH = 96;

export function normalizeBrowserExportFormat(value: unknown): BrowserExportFormat | null {
  return value === 'png' || value === 'pdf' ? value : null;
}

/** Two-digit zero padding for the export timestamp. */
function pad(value: number): string {
  return String(value).padStart(2, '0');
}

export function browserExportTimestamp(now: Date = new Date()): string {
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
}

/**
 * Build a safe default file name such as `example.com-20261129-091500.png`.
 * The host of the page is used when available, otherwise a neutral stem.
 */
export function browserExportFileName(
  pageUrl: string,
  format: BrowserExportFormat,
  now: Date = new Date(),
): string {
  let host = '';
  try {
    const parsed = new URL(pageUrl);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') host = parsed.hostname;
  } catch {
    host = '';
  }
  let stem = host
    .replace(/^www\./i, '')
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/^[-._]+|[-._]+$/g, '')
    .slice(0, MAX_STEM_LENGTH);
  if (!stem || WINDOWS_RESERVED.test(stem)) stem = 'browser-page';
  return `${stem}-${browserExportTimestamp(now)}.${format}`;
}

/** Sanitise a user-provided file name while keeping the requested extension. */
export function sanitizeBrowserExportFileName(
  value: unknown,
  format: BrowserExportFormat,
): string | null {
  if (typeof value !== 'string') return null;
  const raw = value.trim().replace(/[\\/]+/g, '-').replace(/[<>:"|?*\u0000-\u001f]+/g, '-');
  const withoutExtension = raw.replace(/\.(png|pdf)$/i, '');
  let stem = withoutExtension.replace(/[-.\s]+$/g, '').replace(/^[-.\s]+/g, '').slice(0, MAX_STEM_LENGTH);
  if (!stem || WINDOWS_RESERVED.test(stem)) return null;
  return `${stem}.${format}`;
}

export interface DecodedExportData {
  bytes: number;
  format: BrowserExportFormat;
}

/** Check a captured payload's format and size before writing it to disk. */
export function inspectExportPayload(
  base64: string,
  format: BrowserExportFormat,
): DecodedExportData | null {
  if (!base64 || typeof base64 !== 'string') return null;
  const bytes = Math.floor((base64.replace(/=+$/, '').length * 3) / 4);
  if (bytes <= 0 || bytes > BROWSER_EXPORT_LIMITS[format]) return null;
  return { bytes, format };
}

/** Extract the base64 body of a data URL, or an empty string for other URLs. */
export function exportDataUrlBody(dataUrl: unknown): string {
  if (typeof dataUrl !== 'string') return '';
  const marker = ';base64,';
  const index = dataUrl.indexOf(marker);
  return index >= 0 ? dataUrl.slice(index + marker.length) : '';
}

export function browserExportMimeType(format: BrowserExportFormat): string {
  return format === 'png' ? 'image/png' : 'application/pdf';
}
