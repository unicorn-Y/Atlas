import { t } from '../../services/i18n';
import { CheckCircle2, History, MessageCircle, Paperclip, Stethoscope, Trash2, UploadCloud } from 'lucide-react';
import { cn } from '../../ui/cn';
import { buildTicketTimeline, type FeedbackComment, type FeedbackTimelineEvent, type TimelineTicket } from './feedbackTimeline';

const KIND_ICON = {
  created: History,
  status: CheckCircle2,
  comment: MessageCircle,
  attachment: Paperclip,
  attachment_removed: Trash2,
  diagnostics: Stethoscope,
  submitted: UploadCloud,
} as const;

export interface FeedbackTicketTimelineProps {
  readonly ticket: TimelineTicket;
  readonly events?: readonly FeedbackTimelineEvent[];
  readonly comments?: readonly FeedbackComment[];
  readonly className?: string;
}

function formatTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

/** Ordered activity timeline: creation, attachments, status moves and comments. */
export default function FeedbackTicketTimeline({ ticket, events, comments, className }: FeedbackTicketTimelineProps) {
  const timeline = buildTicketTimeline(ticket, { events, comments });
  return <section aria-label={t("工单时间线")} data-feedback-timeline={ticket.id} className={cn('grid gap-2', className)}>
    <h4 className="m-0 flex items-center gap-1.5 text-[12px] font-medium text-fg-2"><History size={12} />{t("状态时间线")}</h4>
    <ol className="m-0 grid list-none gap-0 p-0">
      {timeline.map((event, index) => {
        const Icon = KIND_ICON[event.kind] ?? History;
        return <li key={event.id} data-timeline-kind={event.kind} className="relative flex gap-2 pb-2">
          <span className="relative z-[1] mt-0.5 grid size-5 shrink-0 place-items-center rounded-full bg-sunken text-fg-3">
            <Icon size={11} aria-hidden="true" />
          </span>
          {index < timeline.length - 1 ? <span aria-hidden="true" className="absolute left-[9px] top-5 h-[calc(100%-12px)] w-px bg-line" /> : null}
          <div className="min-w-0 flex-1">
            <p className="m-0 flex flex-wrap items-baseline gap-x-2 text-[11.5px]">
              <span className={cn('font-medium', event.kind === 'status' ? 'text-brand' : 'text-fg-2')}>{t(event.title)}</span>
              <time className="text-[10.5px] tabular-nums text-fg-3">{formatTime(event.at)}</time>
            </p>
            {event.detail ? <p className="mb-0 mt-0.5 whitespace-pre-wrap break-words text-[11px] leading-[1.55] text-fg-3">{t(event.detail)}</p> : null}
          </div>
        </li>;
      })}
    </ol>
  </section>;
}
