import { useLayoutEffect, useRef, type KeyboardEvent } from 'react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface InlineEditorProps {
  value: string;
  /** Accessible name of the textarea. */
  label: string;
  onChange: (value: string) => void;
  /** Called for a plain Enter (IME composition and Shift+Enter excluded). */
  onSave: () => void;
  /** Called for Escape. */
  onCancel: () => void;
  placeholder?: string;
  className?: string;
  /** Accessible hint above the editor explaining the keys. */
  hint?: string;
}

/**
 * Autofocused multi-line inline editor for a short saved draft. Enter saves,
 * Shift+Enter inserts a line break, Enter during IME composition is ignored,
 * and Escape cancels. Height follows content up to six lines.
 */
export function InlineEditor({
  value, label, onChange, onSave, onCancel, placeholder, className, hint,
}: InlineEditorProps) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return;
    const fit = () => {
      node.style.height = 'auto';
      const border = node.offsetHeight - node.clientHeight;
      const line = 22;
      node.style.height = `${Math.min(node.scrollHeight + border, line * 6 + border)}px`;
    };
    fit();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(fit);
    observer.observe(node);
    return () => observer.disconnect();
  }, [value]);

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      onCancel();
      return;
    }
    const composing = event.nativeEvent.isComposing
      || (event.nativeEvent as unknown as { keyCode?: number }).keyCode === 229;
    if (event.key !== 'Enter' || event.shiftKey || composing) return;
    event.preventDefault();
    onSave();
  };

  return <div className={cn('grid gap-1', className)}>
    {hint && <span className="text-[11px] text-fg-3">{hint}</span>}
    <textarea
      ref={ref}
      autoFocus
      rows={1}
      aria-label={label}
      placeholder={placeholder}
      value={value}
      onChange={(event) => onChange(event.currentTarget.value)}
      onKeyDown={onKeyDown}
      className={cn(
        'w-full resize-none rounded-lg bg-sunken px-2.5 py-1.5 text-[13px] leading-[1.55] text-fg',
        'shadow-[inset_0_0_0_1px_var(--line)] outline-none placeholder:text-fg-3',
        'focus:shadow-[inset_0_0_0_1px_var(--brand)]', FOCUS_RING,
      )}
    />
  </div>;
}

export default InlineEditor;