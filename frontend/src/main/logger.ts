/**
 * Electron main-process file logger.
 *
 * Writes bounded, redacted JSONL to `data/logs/electron.log`, the file the
 * diagnostics bundle already collects (``electron*.log*``). Lifecycle and
 * crash records that used to live only in ``backend-stdio.log`` now have their
 * own durable producer, which is what makes the "renderer/electron log" layer
 * in a diagnostics bundle real rather than aspirational.
 *
 * Rotation is size-based at 8 MiB with one compressed-less archive; the
 * backend's midnight/zstd retention loop is separate and never touches this
 * file (it only prunes ``*.zst`` archives plus ``backend.log``-style names).
 */

import { appendFileSync, existsSync, mkdirSync, renameSync, rmSync, statSync } from 'node:fs';
import path from 'node:path';

export const ELECTRON_LOG_MAX_BYTES = 8 * 1024 * 1024;
const MAX_EVENT_CHARS = 120;
const MAX_STRING_CHARS = 400;
const MAX_FIELDS = 30;

const SECRET_TEXT = /\b(api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)(\s*[:=]\s*)([^\s,;]+)/gi;
const BEARER_TEXT = /\bBearer\s+[^\s,;]+/gi;

type Primitive = string | number | boolean | null;
export type DesktopLogLevel = 'debug' | 'info' | 'warn' | 'error';

function redactText(value: string): string {
  return value.replace(BEARER_TEXT, 'Bearer [redacted]').replace(SECRET_TEXT, '$1$2[redacted]');
}

function sanitize(fields: Record<string, unknown>): Record<string, Primitive> {
  const output: Record<string, Primitive> = {};
  let count = 0;
  for (const [rawKey, rawValue] of Object.entries(fields ?? {})) {
    if (count >= MAX_FIELDS) break;
    if (!(rawValue === null || ['string', 'number', 'boolean'].includes(typeof rawValue))) continue;
    const key = String(rawKey).slice(0, 60);
    if (!key) continue;
    output[key] = typeof rawValue === 'string'
      ? redactText(rawValue.slice(0, MAX_STRING_CHARS))
      : rawValue as Primitive;
    count += 1;
  }
  return output;
}

export interface DesktopLoggerOptions {
  readonly maxBytes?: number;
  readonly now?: () => Date;
  readonly append?: (file: string, line: string) => void;
}

export interface DesktopLogger {
  readonly path: string;
  log(level: DesktopLogLevel, event: string, fields?: Record<string, unknown>): void;
  info(event: string, fields?: Record<string, unknown>): void;
  warn(event: string, fields?: Record<string, unknown>): void;
  error(event: string, fields?: Record<string, unknown>): void;
}

/** `data/logs/electron.log` under the same root as the backend log. */
export function desktopLogPath(backendLogPath: string): string {
  return path.join(path.dirname(backendLogPath), 'electron.log');
}

function rotateIfOversized(file: string, maxBytes: number): void {
  try {
    if (!existsSync(file) || statSync(file).size <= maxBytes) return;
    const archive = `${file}.1`;
    rmSync(archive, { force: true });
    renameSync(file, archive);
  } catch {
    // A diagnostic sink must never break the host; if the file is locked the
    // next write appends rather than losing the record.
  }
}

export function createDesktopLogger(
  file: string,
  options: DesktopLoggerOptions = {},
): DesktopLogger {
  const maxBytes = Math.max(1024, options.maxBytes ?? ELECTRON_LOG_MAX_BYTES);
  const now = options.now ?? (() => new Date());
  const append = options.append ?? ((target: string, line: string) => {
    appendFileSync(target, line, 'utf8');
  });

  const log = (
    level: DesktopLogLevel,
    event: string,
    fields: Record<string, unknown> = {},
  ): void => {
    try {
      mkdirSync(path.dirname(file), { recursive: true });
      rotateIfOversized(file, maxBytes);
      const record = {
        timestamp: now().toISOString(),
        level,
        event: (String(event || 'electron.event').trim() || 'electron.event').slice(0, MAX_EVENT_CHARS),
        process: 'electron',
        ...sanitize(fields),
      };
      append(file, `${JSON.stringify(record)}\n`);
    } catch {
      // Never surface a logging failure to the app lifecycle.
    }
  };

  return {
    path: file,
    log,
    info: (event, fields) => log('info', event, fields),
    warn: (event, fields) => log('warn', event, fields),
    error: (event, fields) => log('error', event, fields),
  };
}