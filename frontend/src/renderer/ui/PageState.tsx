import type { ReactNode } from 'react';
import type { LucideIcon } from 'lucide-react';
import { cn } from './cn';

export function PageState({ icon: Icon, title, children, action, tone = 'neutral' }: {
  icon: LucideIcon;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  tone?: 'neutral' | 'loading' | 'error';
}) {
  return <div role={tone === 'error' ? 'alert' : 'status'} className="flex min-w-0 items-start gap-3 rounded-xl border border-line bg-card px-4 py-4">
    <span className={cn('grid size-9 shrink-0 place-items-center rounded-lg', tone === 'error' ? 'bg-danger-soft text-danger' : 'bg-sunken text-fg-2')}>
      <Icon size={17} aria-hidden="true" className={tone === 'loading' ? 'motion-safe:animate-spin' : undefined} />
    </span>
    <div className="min-w-0 flex-1">
      <h2 className="m-0 text-[14px] font-semibold text-heading [overflow-wrap:anywhere]">{title}</h2>
      {children && <div className="mt-1 max-w-[65ch] text-[12.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{children}</div>}
      {action && <div className="mt-2.5 flex flex-wrap gap-2">{action}</div>}
    </div>
  </div>;
}
