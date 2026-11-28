import { t } from '../../services/i18n';
import { Button } from '../../ui/Button';
import { Dialog } from '../../ui/Dialog';
import { Checkbox } from '../primitives/Checkbox';
import { Tag } from '../primitives/Tag';
import { Textarea } from '../primitives/Input';
import { feedbackDialog, feedbackNoteLimit, useFeedbackDialog } from './feedbackDialogStore';
import { FEEDBACK_REASONS } from './feedbackClient';
import type { TrajectorySummary } from './trajectorySnapshot';

/**
 * Structured feedback dialog: a rating is fixed when it opens, negative
 * ratings get reason chips and an optional desensitized turn summary, and the
 * note is capped at the backend's 2000 characters.
 *
 * `trajectory` is computed by the host from the current run's events; it is
 * only attached on submit when the opt-in checkbox is on. A conflict closes
 * the draft (the authoritative state already replaced the cache) and shows a
 * warning toast instead of silently discarding the user's text.
 */
export function FeedbackDialog({ trajectory }: { trajectory?: TrajectorySummary | null }) {
  const view = useFeedbackDialog();
  const target = view.target;
  const negative = target?.rating === 'negative';
  const reasonLabels = view.reasons
    .map((id) => FEEDBACK_REASONS.find((reason) => reason.id === id)?.label ?? id);

  return <Dialog
    open={target !== null}
    onOpenChange={(open) => { if (!open && !view.submitting) feedbackDialog.close(); }}
    label={negative ? '告诉我们哪里不对' : '记录这次好评'}
    className="w-[min(520px,92vw)]"
  >
    <form
      className="grid gap-3.5 p-4 text-[13px] text-fg"
      onSubmit={(event) => {
        event.preventDefault();
        void feedbackDialog.submit(trajectory ?? null);
      }}
    >
      <div className="grid gap-1">
        <div className="flex items-center gap-2">
          <h2 className="m-0 text-[15px] font-semibold text-heading">{negative ? t("告诉我们哪里不对") : t("记录这次好评")}</h2>
          <Tag tone={negative ? 'danger' : 'success'}>{negative ? t("点踩") : t("点赞")}</Tag>
        </div>
        <p className="m-0 text-[12px] leading-[1.5] text-fg-3">
          {negative
            ? t("选择最接近的原因，可以补充说明；这些记录只用于本地复盘与改进。")
            : t("可以补充说明哪些地方做得好；点赞不会附带轨迹摘要。")}
        </p>
      </div>

      {negative && <div role="group" aria-label={t("反馈原因")} className="flex flex-wrap gap-1.5">
        {FEEDBACK_REASONS.map((reason) => {
          const active = view.reasons.includes(reason.id);
          return <button
            key={reason.id}
            type="button"
            aria-pressed={active}
            disabled={view.submitting}
            onClick={() => feedbackDialog.toggleReason(reason.id)}
            className={`inline-flex h-7 items-center rounded-full px-2.5 text-[12px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand ${
              active ? 'bg-brand-soft text-brand shadow-[inset_0_0_0_1px_var(--brand)]' : 'text-fg-2 shadow-[inset_0_0_0_1px_var(--line-strong)] hover:bg-hover hover:text-fg'
            }`}
          >{reason.label}</button>;
        })}
      </div>}

      <label className="grid gap-1">
        <span className="text-[12px] font-medium text-fg-2">{t(`补充说明（可选）`)}</span>
        <Textarea
          aria-label={t("补充说明")}
          rows={4}
          maxRows={6}
          maxLength={feedbackNoteLimit}
          readOnly={view.submitting}
          value={view.note}
          placeholder={negative ? '例如：漏掉了我明确要求的第 3 步' : '例如：解释很清楚，改动也很克制'}
          onChange={(event) => feedbackDialog.setNote(event.currentTarget.value)}
        />
        <span className="justify-self-end text-[11px] text-fg-3">{view.note.length}/{feedbackNoteLimit}</span>
      </label>

      {negative && <div className="grid gap-1 rounded-lg bg-sunken p-2.5">
        <Checkbox
          checked={view.includeTrajectory}
          disabled={view.submitting || !trajectory}
          onChange={(checked) => feedbackDialog.setIncludeTrajectory(checked)}
          label={t("附带本轮脱敏轨迹摘要")}
          description={t("只包含轮次、事件数、工具名称和错误数，不包含任何消息正文、参数或路径；摘要 ID 保存在本地反馈账本，便于复盘。")}
        />
        <span className="pl-6 font-mono text-[10.5px] text-fg-3" data-trajectory-id>
          {trajectory
            ? t(`${view.includeTrajectory ? 'ID' : '可用摘要'}：${trajectory.id} · ${trajectory.events} 个事件 · ${trajectory.tools.length} 个工具`)
            : t("这一轮还没有可用的轨迹摘要")}
        </span>
      </div>}

      {view.error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{view.error}</p>}

      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 truncate text-[11px] text-fg-3" title={reasonLabels.join('、')}>
          {reasonLabels.length ? t(`已选：${reasonLabels.join('、')}`) : negative ? t("可以只选原因，不写说明") : t("点赞会立刻记录")}
        </span>
        <span className="flex gap-2">
          <Button type="button" variant="ghost" disabled={view.submitting} onClick={() => feedbackDialog.close()}>{t(`取消`)}</Button>
          <Button type="submit" variant="primary" disabled={view.submitting}>
            {view.submitting ? t("正在提交…") : negative ? t("提交反馈") : t("记录点赞")}
          </Button>
        </span>
      </div>
    </form>
  </Dialog>;
}

export default FeedbackDialog;