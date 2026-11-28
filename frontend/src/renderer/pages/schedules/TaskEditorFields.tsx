import { localizeTable, t } from '../../services/i18n';
/** 计划任务编辑器字段：名称、指令、目标会话、频率、时区与时间。 */
import { useId, type ReactNode } from 'react';
import { AlertCircle, CalendarClock, CalendarDays, Clock3, Globe2, Repeat, Timer } from 'lucide-react';
import { cn } from '../../ui/cn';
import { parseCronExpression } from './cron.ts';
import type { FrequencyPreset, TimingDraft } from './editor-timing.ts';
import {
  defaultTiming, describeTimingDraft, nextTimingOccurrences, timingFromRecord,
  timingIssue, triggerFromDraft,
} from './editor-timing.ts';
import { zoneChoices, zoneLabel } from './schedule-format.ts';
import { loadRecentTimeZones, rememberTimeZone } from './recent-time-zones.ts';
import type { AtlasScheduleRecord } from './task-record.ts';
import { taskName, taskPrompt } from './task-record.ts';
import { formatInstantInZone, systemTimeZone } from './time-zone.ts';

export interface TaskEditorDraft extends TimingDraft {
  readonly name: string;
  readonly prompt: string;
  /** 留空表示每次执行新建会话。 */
  readonly conversationId: string;
}

/** 新建任务的初始值：一小时后执行一次，名称为空。 */
export function newTaskDraft(now = Date.now()): TaskEditorDraft {
  return Object.assign({}, defaultTiming(now), { name: '', prompt: '', conversationId: '' });
}

/** 从已存记录恢复编辑器值；不归一化无法引导表达的规则。 */
export function taskDraft(record: AtlasScheduleRecord, now = Date.now()): TaskEditorDraft {
  return Object.assign({}, timingFromRecord(record, now), {
    name: taskName(record),
    prompt: taskPrompt(record),
    conversationId: record.payload.conversation_id ?? '',
  });
}

const FIELD = 'h-9 w-full rounded-lg bg-sunken px-3 text-[13px] text-fg outline-none ring-1 ring-line focus:ring-brand disabled:opacity-60';
const AREA = 'w-full resize-y rounded-lg bg-sunken px-3 py-2 text-[13px] leading-relaxed text-fg outline-none ring-1 ring-line focus:ring-brand disabled:opacity-60';
const LABEL = 'grid gap-1 text-[11.5px] text-fg-3';
const SECTION = 'grid gap-3 rounded-xl bg-sunken p-3 ring-1 ring-line';

const WEEKDAYS: readonly { readonly iso: number; readonly label: string }[] = localizeTable([
  { iso: 1, label: t("周一") }, { iso: 2, label: t("周二") }, { iso: 3, label: t("周三") },
  { iso: 4, label: t("周四") }, { iso: 5, label: t("周五") }, { iso: 6, label: t("周六") },
  { iso: 7, label: t("周日") },
]);

const FREQUENCY_OPTIONS: readonly { readonly id: FrequencyPreset | 'weekdays'; readonly label: string }[] = localizeTable([
  { id: 'daily', label: t("每天") },
  { id: 'weekdays', label: t("工作日（周一至周五）") },
  { id: 'weekly', label: t("每周") },
  { id: 'monthly', label: t("每月") },
  { id: 'hourly', label: t("每 N 小时") },
  { id: 'minutely', label: t("每 N 分钟") },
  { id: 'once', label: t("执行一次") },
  { id: 'advanced', label: t("高级 cron") },
]);

export interface TaskEditorFieldsProps {
  readonly draft: TaskEditorDraft;
  readonly onChange: (draft: TaskEditorDraft) => void;
  readonly disabled?: boolean;
  readonly now?: number;
  readonly systemZone?: string;
  readonly idPrefix?: string;
}

/**
 * 受控编辑器字段；只渲染，不直接写后端，保存由页面负责。
 *
 * 与 DSH `TaskEditorFields` 一样，切换到高级模式时会把当前引导值转成 cron
 * 原文，避免用户面对空白框；切回来时保留最近一次文本。
 */
export function TaskEditorFields({
  draft, onChange, disabled = false, now = Date.now(), systemZone = systemTimeZone(), idPrefix,
}: TaskEditorFieldsProps): ReactNode {
  const generatedId = useId().replace(/:/g, '');
  const baseId = idPrefix ?? `schedule-${generatedId}`;
  const rowId = (name: string): string => `${baseId}-${name}`;
  const change = (patch: Partial<TaskEditorDraft>): void => { onChange(Object.assign({}, draft, patch)); };
  const frequencyValue: FrequencyPreset | 'weekdays' = draft.frequency === 'weekly'
    && draft.weekdays.length === 5
    && [1, 2, 3, 4, 5].every((day) => draft.weekdays.includes(day))
    ? 'weekdays'
    : draft.frequency;
  const zones = Array.from(new Set(loadRecentTimeZones(systemZone).concat(zoneChoices(draft.timeZone, systemZone, now))));
  const timingError = timingIssue(draft);
  const preview = describeTimingDraft(draft);
  const occurrences = timingError === undefined ? nextTimingOccurrences(draft, 3, now) : [];
  const cronParsed = draft.frequency === 'advanced' ? parseCronExpression(draft.cron) : undefined;
  const advancedRetained = draft.frequency === 'advanced'
    && draft.cron.trim() === '' && draft.retainedTrigger !== undefined;

  const pickFrequency = (value: string): void => {
    if (value === 'weekdays') {
      change({ frequency: 'weekly', weekdays: [1, 2, 3, 4, 5] });
      return;
    }
    const frequency = value as FrequencyPreset;
    if (frequency === 'advanced') {
      const current = draft.frequency === 'advanced' ? draft.cron : triggerFromDraft(draft).cron_expr;
      const interval = /^[1-9]\d*$/.test(draft.interval) ? Number(draft.interval) : 1;
      const generated = current !== '' ? current
        : draft.frequency === 'hourly' ? `0 */${interval} * * *`
          : draft.frequency === 'minutely' ? `*/${interval} * * * *` : '';
      change({ frequency, cron: generated });
      return;
    }
    change({ frequency });
  };

  const pickTime = (value: string): void => {
    change({
      dailyTime: value,
      start: `${draft.start.slice(0, 10)}T${value}:00`,
    });
  };

  return (
    <fieldset disabled={disabled} className="grid min-w-0 gap-3" aria-label={t("计划任务字段")}>
      <label className={LABEL} htmlFor={rowId('name')}>
        {t("名称")}
        <input
          id={rowId('name')}
          className={FIELD}
          value={draft.name}
          maxLength={120}
          required
          placeholder={t("例如：每日早报")}
          onChange={(event) => { change({ name: event.target.value }); }}
        />
      </label>
      <label className={LABEL} htmlFor={rowId('prompt')}>
        {t("指令")}
        <textarea
          id={rowId('prompt')}
          className={cn(AREA, 'min-h-20')}
          value={draft.prompt}
          required
          placeholder={t("到点后要 Agent 做的事")}
          onChange={(event) => { change({ prompt: event.target.value }); }}
        />
      </label>
      <label className={LABEL} htmlFor={rowId('conversation')}>
        {t("目标会话 ID（可选）")}
        <input
          id={rowId('conversation')}
          className={FIELD}
          value={draft.conversationId}
          placeholder={t("留空则每次执行新建会话")}
          onChange={(event) => { change({ conversationId: event.target.value.trim() }); }}
        />
        <span className="text-[11px] text-fg-3">{t(`填写后复用该会话；留空则由自动化引擎新建会话。`)}</span>
      </label>

      <section className={SECTION} aria-label={t("时间规则")}>
        <div className="flex items-center gap-2 text-[12px] font-medium text-fg">
          <Repeat size={14} className="text-fg-3" />{t("时间规则")}
        </div>
        <label className={LABEL} htmlFor={rowId('frequency')}>
          {t("重复")}
          <select
            id={rowId('frequency')}
            className={FIELD}
            value={frequencyValue}
            onChange={(event) => { pickFrequency(event.target.value); }}
          >
            {FREQUENCY_OPTIONS.map((option) => (
              <option key={option.id} value={option.id}>{option.label}</option>
            ))}
          </select>
        </label>

        {(draft.frequency === 'minutely' || draft.frequency === 'hourly') && (
          <label className={LABEL} htmlFor={rowId('interval')}>
            {t("间隔（")}{draft.frequency === 'hourly' ? t("小时") : t("分钟")}）
            <input
              id={rowId('interval')}
              className={FIELD}
              type="number"
              min={1}
              max={9999}
              value={draft.interval}
              onChange={(event) => { change({ interval: event.target.value }); }}
            />
          </label>
        )}

        {draft.frequency === 'weekly' && (
          <div className={LABEL} role="group" aria-label={t("每周执行日")}>
            {t("星期")}
            <div className="flex flex-wrap gap-1.5">
              {WEEKDAYS.map(({ iso, label }) => {
                const active = draft.weekdays.includes(iso);
                return (
                  <button
                    key={iso}
                    type="button"
                    aria-pressed={active}
                    className={cn(
                      'h-7 rounded-lg px-2 text-[12px] pressable ring-1 ring-line',
                      active ? 'bg-selected font-medium text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg',
                    )}
                    onClick={() => {
                      change({
                        weekdays: active
                          ? draft.weekdays.filter((day) => day !== iso)
                          : draft.weekdays.concat(iso).sort((left, right) => left - right),
                      });
                    }}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {draft.frequency === 'monthly' && (
          <label className={LABEL} htmlFor={rowId('month-day')}>
            {t("每月第几日")}
            <input
              id={rowId('month-day')}
              className={FIELD}
              type="number"
              min={1}
              max={31}
              value={draft.monthDay}
              onChange={(event) => { change({ monthDay: Number(event.target.value) }); }}
            />
            <span className="text-[11px] text-fg-3">{t(`短月没有该日时自然跳过。`)}</span>
          </label>
        )}

        {draft.frequency === 'once' && (
          <div className="grid gap-3 sm:grid-cols-2">
            <label className={LABEL} htmlFor={rowId('date')}>
              {t("日期")}
              <input
                id={rowId('date')}
                className={FIELD}
                type="date"
                value={draft.start.slice(0, 10)}
                onChange={(event) => {
                  if (event.target.value === '') return;
                  change({ start: `${event.target.value}T${draft.start.slice(11, 16)}:00` });
                }}
              />
            </label>
            <label className={LABEL} htmlFor={rowId('once-time')}>
              {t("时间")}
              <input
                id={rowId('once-time')}
                className={FIELD}
                type="time"
                value={draft.start.slice(11, 16)}
                onChange={(event) => {
                  if (event.target.value === '') return;
                  change({ start: `${draft.start.slice(0, 10)}T${event.target.value}:00` });
                }}
              />
            </label>
          </div>
        )}

        {(draft.frequency === 'daily' || draft.frequency === 'weekly' || draft.frequency === 'monthly') && (
          <label className={LABEL} htmlFor={rowId('daily-time')}>
            {t("时间")}
            <input
              id={rowId('daily-time')}
              className={FIELD}
              type="time"
              value={draft.dailyTime}
              onChange={(event) => {
                if (event.target.value !== '') pickTime(event.target.value);
              }}
            />
          </label>
        )}

        <label className={LABEL} htmlFor={rowId('timezone')}>
          <span className="inline-flex items-center gap-1"><Globe2 size={12} />{t("时区")}</span>
          <select
            id={rowId('timezone')}
            className={FIELD}
            value={draft.timeZone}
            disabled={draft.frequency === 'minutely' || draft.frequency === 'hourly'}
            onChange={(event) => {
              rememberTimeZone(loadRecentTimeZones(systemZone), event.target.value);
              change({ timeZone: event.target.value, timeZoneDefaulted: false });
            }}
          >
            {zones.map((zone) => (
              <option key={zone} value={zone}>
                {zone === systemZone ? t(`${zone}（本机）`) : zone}
              </option>
            ))}
          </select>
          {draft.frequency === 'minutely' || draft.frequency === 'hourly' ? (
            <span className="text-[11px] text-fg-3">{t(`固定间隔按绝对秒数运行，不使用时区。`)}</span>
          ) : (
            <span className="text-[11px] text-fg-3">{t(`
 ${zoneLabel(draft.timeZone, now)}；cron 按此时区解释。
 `)}</span>
          )}
        </label>

        {draft.frequency === 'advanced' && (
          <label className={LABEL} htmlFor={rowId('cron')}>
            <span className="inline-flex items-center gap-1"><Clock3 size={12} />{t("cron 表达式（5 字段：分 时 日 月 周）")}</span>
            <textarea
              id={rowId('cron')}
              className={cn(AREA, 'min-h-16 font-mono text-[12.5px]')}
              value={draft.cron}
              placeholder={t("例如：0 9 * * 1-5")}
              aria-invalid={timingError !== undefined}
              onChange={(event) => { change({ cron: event.target.value }); }}
            />
            {advancedRetained && (
              <span className="text-[11px] text-fg-3">{t(`当前规则无法用引导控件表达，保存时会保留原规则，不做改写。`)}</span>
            )}
          </label>
        )}

        {timingError !== undefined && (
          <p role="alert" className="m-0 flex items-start gap-1.5 text-[12px] text-danger">
            <AlertCircle size={14} className="mt-0.5 shrink-0" />{timingError}
          </p>
        )}
        {draft.frequency === 'advanced' && timingError === undefined && cronParsed === undefined && !advancedRetained && (
          <p className="m-0 text-[12px] text-fg-3">{t(`输入 5 字段 cron 表达式。`)}</p>
        )}
      </section>

      <section className="grid gap-1.5 rounded-xl bg-sunken p-3 text-[12px] text-fg-2 ring-1 ring-line" aria-label={t("触发预览")}>
        <div className="flex items-center gap-1.5 text-[11.5px] text-fg-3">
          <CalendarClock size={13} />{t("触发预览")}
        </div>
        <p className="m-0 text-[13px] text-fg">{preview}</p>
        {occurrences.length > 0 ? (
          <p className="m-0 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px] text-fg-3">
            <Timer size={12} className="shrink-0" />
            {occurrences.map((instant) => (
              <time key={instant} dateTime={new Date(instant).toISOString()}>
                {formatInstantInZone(instant, draft.timeZone)}
              </time>
            ))}
            {(draft.frequency === 'minutely' || draft.frequency === 'hourly') && (
              <span>{t(`（按现在起算）`)}</span>
            )}
          </p>
        ) : (
          <p className="m-0 flex items-center gap-1.5 text-[11.5px] text-fg-3">
            <CalendarDays size={12} />{t("未来 8 年内没有可计算的触发时间。")}
          </p>
        )}
      </section>
    </fieldset>
  );
}