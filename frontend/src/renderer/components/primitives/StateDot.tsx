import { cn } from '../../ui/cn';

/** Semantic states shared by tool steps, jobs and connection badges. */
export type StateDotState = 'done' | 'warning' | 'ongoing' | 'error' | 'idle';

const FILL: Record<Exclude<StateDotState, 'ongoing'>, string> = {
  done: 'bg-ok',
  warning: 'bg-warn',
  error: 'bg-danger',
  idle: 'bg-line-strong',
};

export interface StateDotProps {
  state: StateDotState;
  /** Diameter in px; defaults to 14 for the spinner and 10 for solid dots. */
  size?: number;
  /**
   * Accessible name. Omit only when adjacent text already states the same
   * thing: an unlabeled dot is decorative and hidden from assistive tech.
   */
  label?: string;
  /** Filled check for `done` instead of a plain disc (step timelines). */
  appearance?: 'dot' | 'step';
  className?: string;
}

/**
 * State indicator. `ongoing` renders a CSS spinner; every other state is a
 * colored disc. With `label` it becomes an image with that name, otherwise it
 * is aria-hidden so screen readers read the adjacent text once.
 */
export function StateDot({ state, size, label, appearance = 'dot', className }: StateDotProps) {
  const edge = size ?? (state === 'ongoing' ? 14 : 10);
  const shared = label === undefined
    ? { 'aria-hidden': true as const }
    : { role: 'img' as const, 'aria-label': label };
  if (state === 'ongoing') {
    return <svg
      {...shared}
      data-state="ongoing"
      width={edge}
      height={edge}
      viewBox="0 0 24 24"
      className={cn('shrink-0 animate-spin', className)}
    >
      <circle cx="12" cy="12" r="9.5" fill="none" stroke="var(--line-strong)" strokeWidth="2.5" />
      <path d="M12 2.5a9.5 9.5 0 0 1 9.5 9.5" fill="none" stroke="var(--brand)" strokeWidth="2.5" strokeLinecap="round" />
    </svg>;
  }
  return <span
    {...shared}
    data-state={state}
    style={{ width: edge, height: edge }}
    className={cn('inline-grid shrink-0 place-items-center rounded-full', FILL[state], appearance === 'step' && 'rounded-[4px]', className)}
  />;
}

export default StateDot;