/** 记忆页面各视图共用的两步确认按钮、紧凑空态与路径 chip。 */

import { useEffect, useState, type ReactNode } from 'react';

export function ConfirmButton({
  label,
  confirm,
  disabled = false,
  onConfirm,
}: {
  label: string;
  confirm: string;
  disabled?: boolean;
  onConfirm: () => void;
}) {
  const [asked, setAsked] = useState(false);
  useEffect(() => {
    if (!asked) return;
    const timer = window.setTimeout(() => setAsked(false), 3000);
    return () => window.clearTimeout(timer);
  }, [asked]);
  return <button
    type="button"
    className={`inline-flex h-8 shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg px-3 text-[12.5px] font-medium pressable disabled:pointer-events-none disabled:opacity-45 ${asked
      ? 'bg-danger-soft text-danger hover:brightness-110'
      : 'text-fg-2 hover:bg-hover hover:text-fg'}`}
    disabled={disabled}
    onClick={() => {
      if (asked) {
        setAsked(false);
        onConfirm();
      } else {
        setAsked(true);
      }
    }}
  >
    {asked ? confirm : label}
  </button>;
}

/** 紧凑空态：图标 + 一句说明 + 最多一个直接行动。 */
export function EmptyState({ icon, title, hint, action }: {
  icon: ReactNode;
  title: string;
  hint?: string;
  action?: ReactNode;
}) {
  return <div className="grid place-items-center gap-1.5 rounded-2xl bg-card px-6 py-9 text-center ring-1 ring-line">
    <span className="mb-0.5 grid size-9 place-items-center rounded-xl bg-sunken text-fg-3" aria-hidden="true">{icon}</span>
    <b className="text-[13.5px] font-medium text-heading">{title}</b>
    {hint ? <p className="m-0 max-w-[48ch] text-[12.5px] leading-relaxed text-fg-3">{hint}</p> : null}
    {action ? <div className="mt-2">{action}</div> : null}
  </div>;
}

/** 路径/URL 用等宽 chip 展示；过长时截断并保留完整 title。 */
export function PathChip({ value, className = '' }: { value: string; className?: string }) {
  return <code
    className={`inline-block max-w-full truncate rounded-md bg-code px-1.5 py-0.5 align-bottom font-mono text-[12px] text-fg-2 ${className}`}
    title={value}
  >{value}</code>;
}