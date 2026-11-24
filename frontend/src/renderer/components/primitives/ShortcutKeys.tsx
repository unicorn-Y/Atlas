import { cn } from '../../ui/cn';

export interface ShortcutKeysProps {
  /** Effective key labels; `'+'` renders as a separator rather than a keycap. */
  keys: readonly string[];
  variant?: 'plain' | 'tooltip';
  className?: string;
}

/**
 * Platform-formatted keycaps supplied by the caller (this component does not
 * own binding defaults or localized copy). Adjacent modifier keys and `+`
 * read as one combination for assistive technology.
 */
export function ShortcutKeys({ keys, variant = 'plain', className }: ShortcutKeysProps) {
  const spoken = keys.join(' ');
  return <span
    role="img"
    aria-label={spoken}
    className={cn('inline-flex items-center gap-0.5 align-middle', variant === 'tooltip' && 'text-fg-3', className)}
  >
    {keys.map((key, index) => key === '+'
      ? <span key={`separator-${index}`} data-separator="" aria-hidden className="px-0.5 text-[10.5px] text-fg-3">+</span>
      : <kbd
        key={`${key}-${index}`}
        aria-hidden
        className={cn(
          'inline-flex h-5 min-w-5 items-center justify-center rounded-[5px] px-1 font-sans text-[10.5px] text-fg-3',
          'shadow-[inset_0_0_0_1px_var(--line-strong)]',
        )}
      >{key}</kbd>)}
  </span>;
}

export default ShortcutKeys;