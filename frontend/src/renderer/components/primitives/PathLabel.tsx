import { cn } from '../../ui/cn';

export interface PathLabelProps {
  /** Path text; the component shortens the middle, never the file name. */
  path: string;
  /** Maximum characters before the middle is elided. */
  maxChars?: number;
  className?: string;
}

/**
 * Single-line path with a middle ellipsis. The full path stays in `title` and
 * `aria-label`, so truncation is visual only.
 */
export function PathLabel({ path, maxChars = 44, className }: PathLabelProps) {
  const text = shortenPath(path, maxChars);
  return <span
    title={path}
    aria-label={path}
    className={cn('inline-block max-w-full truncate align-bottom font-mono text-[11.5px] text-fg-2', className)}
  >{text}</span>;
}

/** Keep the first directory segment and the final segments; the tail matters most. */
export function shortenPath(path: string, maxChars = 44): string {
  if (path.length <= maxChars || maxChars < 8) return path;
  const normalized = path.replace(/\\/g, '/');
  const segments = normalized.split('/').filter(Boolean);
  const file = segments[segments.length - 1] ?? normalized;
  if (file.length >= maxChars - 6) return `…/${file.slice(-(maxChars - 3))}`;
  const first = segments[0] ?? '';
  const head = first ? `${first}/…` : '…';
  let tail = file;
  for (let index = segments.length - 2; index >= 1; index -= 1) {
    const candidate = `${segments[index]}/${tail}`;
    if (`${head}/${candidate}`.length > maxChars) break;
    tail = candidate;
  }
  return `${head}/${tail}`;
}

export default PathLabel;