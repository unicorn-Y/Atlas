import { createContext, useContext, useRef, useState, type ReactNode } from 'react';
import * as D from '@radix-ui/react-dialog';
import { cn } from './cn';

const ParentDialog = createContext<HTMLDivElement | null>(null);

/** Modal surface with a dimmed backdrop. Escape and backdrop clicks close it. */
export function Dialog({ open, onOpenChange, label, children, className, align = 'center', initialFocus, withinParent = false, onEscapeKeyDown }: {
  open: boolean; onOpenChange: (open: boolean) => void; label: string; children: ReactNode; className?: string; align?: 'center' | 'top'; initialFocus?: string; withinParent?: boolean;
  onEscapeKeyDown?: (event: KeyboardEvent) => void;
}) {
  const opener = useRef<HTMLElement | null>(null);
  const [surface, setSurface] = useState<HTMLDivElement | null>(null);
  const owner = useContext(ParentDialog);
  const container = withinParent ? owner : null;
  return <D.Root open={open} onOpenChange={onOpenChange}>
    <D.Portal container={container ?? undefined}>
      <D.Overlay className={cn('anim-fade inset-0 z-50 bg-black/35 backdrop-blur-[2px] dark:bg-black/55', container ? 'absolute' : 'fixed')} />
      <D.Content ref={setSurface} aria-describedby={undefined} onEscapeKeyDown={onEscapeKeyDown}
        onOpenAutoFocus={initialFocus ? (event) => {
          opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
          const target = event.target instanceof HTMLElement ? event.target.querySelector<HTMLElement>(initialFocus) : null;
          if (target) { event.preventDefault(); target.focus({ preventScroll: true }); }
        } : undefined}
        onCloseAutoFocus={initialFocus ? (event) => {
          const target = opener.current;
          if (target?.isConnected) { event.preventDefault(); target.focus({ preventScroll: true }); }
        } : undefined}
        className={cn('pop anim-pop left-1/2 z-50 -translate-x-1/2 overflow-hidden rounded-2xl outline-none',
          container ? 'absolute max-w-[calc(100%-24px)]' : 'fixed',
          align === 'center' ? 'top-1/2 -translate-y-1/2' : 'top-[14vh]', className)}>
        <D.Title className="sr-only">{label}</D.Title>
        <ParentDialog.Provider value={surface}>{children}</ParentDialog.Provider>
      </D.Content>
    </D.Portal>
  </D.Root>;
}
