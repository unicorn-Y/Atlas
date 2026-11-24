import { useLayoutEffect, useMemo, useRef } from 'react';
import { Toast } from '../primitives/Toast';
import { FeedbackDialog } from './FeedbackDialog';
import { feedbackDialog, useFeedbackDialog } from './feedbackDialogStore';
import { buildTrajectorySummary } from './trajectorySnapshot';
import type { AgentEvent } from '../../../types/runtime';

/**
 * One mounted dialog and toast for the whole thread.
 *
 * The trajectory summary is derived only while a negative draft is open, and
 * only from the current run's events. The events ref keeps the closure fresh
 * without rebuilding the summary on every streaming delta.
 */
export function FeedbackHost({ events, conversationId }: {
  events: readonly AgentEvent[];
  conversationId: string;
}) {
  const view = useFeedbackDialog();
  const eventsRef = useRef(events);
  useLayoutEffect(() => { eventsRef.current = events; }, [events]);
  const target = view.target;
  // Computed whenever a negative draft belongs to this conversation, so the
  // opt-in can preview the id before it is checked; submission still attaches
  // it only when `includeTrajectory` is true.
  const wantsTrajectory = target?.conversationId === conversationId && target.rating === 'negative';
  const trajectory = useMemo(
    () => wantsTrajectory && eventsRef.current.length > 0 ? buildTrajectorySummary(eventsRef.current) : null,
    [wantsTrajectory, events],
  );
  const toast = view.toast;
  return <>
    <FeedbackDialog trajectory={trajectory} />
    {toast && <Toast
      key={toast.seq}
      text={toast.text}
      tone={toast.tone}
      holdMs={3200}
      onDone={() => feedbackDialog.dismissToast(toast.seq)}
    />}
  </>;
}

export default FeedbackHost;