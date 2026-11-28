import { useCallback, useEffect, useRef, useState } from 'react';
import { ThumbsDown, ThumbsUp } from 'lucide-react';
import { IconButton } from '../primitives/IconButton';
import { useAtlasStore } from '../../store/useAtlasStore';
import { feedbackState, useFeedbackItem, useFeedbackPending, useFeedbackRuntime } from './feedbackState';
import { feedbackDialog } from './feedbackDialogStore';
import type { FeedbackRating } from './feedbackClient';
import { t } from '../../services/i18n';

/**
 * Like/dislike pair in an assistant message's action row.
 *
 * - The first hover/focus seeds the conversation's feedback list, so a row
 *   never opens the dialog for a rating it already has.
 * - Clicking the recorded rating retracts it (compare-and-set on the version).
 * - Clicking the other rating opens the structured dialog and records only
 *   after submission.
 * - A recorded rating stays filled (`aria-pressed`) even after the pointer
 *   leaves the row.
 */
export function FeedbackActions({ messageId, conversationId }: {
  messageId: string;
  /** Defaults to the active conversation; tests pass it explicitly. */
  conversationId?: string;
}) {
  const activeConversationId = useAtlasStore((state) => state.activeConversationId);
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const connected = useAtlasStore((state) => state.connected);
  const conversation = conversationId ?? activeConversationId;
  const item = useFeedbackItem(conversation, messageId);
  const pending = useFeedbackPending(conversation, messageId);
  const runtime = useFeedbackRuntime(conversation);
  const [failure, setFailure] = useState<string | null>(null);
  const seeded = useRef(false);

  const seed = useCallback(() => {
    if (seeded.current || !conversation || !apiBaseUrl || !connected) return;
    seeded.current = true;
    void feedbackState.ensure(apiBaseUrl, conversation);
  }, [apiBaseUrl, conversation]);

  useEffect(() => {
    if (!failure) return;
    const timer = window.setTimeout(() => setFailure(null), 4000);
    return () => window.clearTimeout(timer);
  }, [failure]);

  const choose = (rating: FeedbackRating) => {
    if (!conversation || !apiBaseUrl || !connected || pending) return;
    setFailure(null);
    void feedbackState.ensure(apiBaseUrl, conversation).then(() => {
      const current = feedbackState.item(conversation, messageId);
      if (current?.rating === rating) {
        void feedbackState.retract(apiBaseUrl, conversation, messageId).then((result) => {
          if (!result.ok) setFailure(result.message ?? t('撤销反馈失败'));
        });
        return;
      }
      // The active run id is not the message's run (history rows span runs), so
      // feedback leaves `run_id` unset rather than misattributing it.
      feedbackDialog.open({ apiBaseUrl, conversationId: conversation, messageId, rating });
    });
  };

  if (!conversation || !connected) return null;

  const rating = item?.rating;
  const likeLabel = rating === 'positive' ? '取消点赞' : '点赞';
  const dislikeLabel = rating === 'negative' ? '取消点踩' : '点踩';
  const status = failure ?? (runtime.state === 'error' ? `反馈状态读取失败：${runtime.error ?? '后端暂时不可用'}` : null);

  return <>
    <IconButton
      label={likeLabel}
      tooltip={likeLabel}
      pressed={rating === 'positive'}
      disabled={pending}
      icon={rating === 'positive' ? <ThumbsUp aria-hidden /> : <ThumbsUp aria-hidden className="opacity-70" />}
      onPointerEnter={seed}
      onFocus={seed}
      onClick={() => choose('positive')}
    />
    <IconButton
      label={dislikeLabel}
      tooltip={dislikeLabel}
      pressed={rating === 'negative'}
      disabled={pending}
      icon={<ThumbsDown aria-hidden className={rating === 'negative' ? '' : 'opacity-70'} />}
      onPointerEnter={seed}
      onFocus={seed}
      onClick={() => choose('negative')}
    />
    {status && <span role="status" aria-live="polite" className="ml-1 max-w-[220px] truncate text-[11px] text-fg-3" title={status}>{status}</span>}
  </>;
}

export default FeedbackActions;