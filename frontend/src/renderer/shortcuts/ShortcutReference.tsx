import { localizeTable, t } from '../services/i18n';
import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { Plus, RotateCcw, Search, X } from 'lucide-react';
import {
  findShortcutConflict,
  matchesShortcutSearch,
  sameBindings,
  SHORTCUTS,
  type ShortcutAction,
} from '../services/shortcuts';
import { Kbd } from '../ui/Kbd';
import { cn } from '../ui/cn';
import { KeybindingsConflictNotice, actionLabel } from './KeybindingsConflictNotice';
import { bindingIssues, collectBindingConflicts, describeBindingIssue } from './bindingConflicts';
import { captureShortcut, shortcutActionLabel, transferShortcutBinding } from './shortcutRecording';
import { useKeybindings } from './useKeybindings';
import { referenceShortcutLabel } from './referenceKeys';

type RecordingTarget = { action: ShortcutAction; bindingIndex: number | null };

const GROUP_ORDER = localizeTable(['对话', '窗口', '侧栏', '差异'] as const);

function groupFor(action: ShortcutAction): string {
  if (action.startsWith('sidebar')) return t("侧栏");
  if (action.startsWith('diff') || action === 'openDiff') return t("差异");
  if (['palette', 'newTask', 'temporaryChat', 'settings', 'focusComposer', 'stopRun', 'sendNow', 'stashInput'].includes(action)) return t("对话");
  return t("窗口");
}

/**
 * Searchable shortcut reference with inline recording.
 *
 * Mirrors DSH `ShortcutReference` (packages/client/ui-shortcuts/src/client/
 * Reference.tsx): one modal lists every command, fixed commands are read-only,
 * customized rows enter an inline editor, and Esc closes the editor before the
 * dialog. Atlas has no fixed-shortcut registry, so every SHORTCUTS row is
 * editable; the editor and persistence are the same KeybindingsSync/u6 path
 * Settings → 快捷键 uses (see useKeybindings).
 */
export function ShortcutReference({
  apiBaseUrl,
  onClose,
  variant = 'standalone',
}: {
  apiBaseUrl: string;
  onClose: () => void;
  /** embedded = stacked inside the Settings dialog surface; standalone = body overlay. */
  variant?: 'standalone' | 'embedded';
}) {
  const {
    bindings, defaults, note, setNote, conflict, replayConflicts, resolutions,
    update, reloadFromFile, retrySave, chooseResolution, applyResolutions,
  } = useKeybindings(apiBaseUrl);
  const [recording, setRecording] = useState<RecordingTarget | null>(null);
  const [pendingTransfer, setPendingTransfer] = useState<Extract<ReturnType<typeof captureShortcut>, { kind: 'transfer' }> | null>(null);
  const [query, setQuery] = useState('');
  const searchRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLElement>(null);

  useEffect(() => {
    searchRef.current?.focus();
  }, []);

  const visible = useMemo(() => SHORTCUTS.filter((item) => (
    [item.label, item.hint ?? '', item.action, ...bindings[item.action]]
      .some((value) => matchesShortcutSearch(value, query))
  )), [bindings, query]);
  const groups = GROUP_ORDER
    .map((group) => [group, visible.filter((item) => groupFor(item.action) === group)] as const)
    .filter(([, items]) => items.length > 0);
  const changed = SHORTCUTS.some(({ action }) => !sameBindings(bindings[action], defaults[action]));
  const conflicts = useMemo(() => collectBindingConflicts(bindings), [bindings]);

  const restoreAction = (action: ShortcutAction) => {
    const combo = defaults[action][0];
    const conflicting = combo && findShortcutConflict(action, combo, bindings);
    if (conflicting) {
      setNote(`${combo} 已分配给「${actionLabel(conflicting)}」，无法恢复此项默认快捷键`);
      return;
    }
    update(
      { ...bindings, [action]: defaults[action] },
      { kind: 'reset', action, bindings: defaults[action] },
    );
    setNote('已恢复此项默认快捷键');
  };

  const record = (target: RecordingTarget, event: ReactKeyboardEvent<HTMLButtonElement>) => {
    event.preventDefault();
    event.stopPropagation();
    const outcome = captureShortcut(event.nativeEvent, target, bindings);
    switch (outcome.kind) {
      case 'ignored':
        return;
      case 'cancel':
        setRecording(null);
        setNote('已取消录入');
        return;
      case 'cleared':
        update(outcome.bindings, outcome.edit);
        setRecording(null);
        setNote(outcome.message);
        return;
      case 'unchanged':
        setRecording(null);
        setNote('');
        return;
      case 'rejected':
        setNote(outcome.message);
        return;
      case 'transfer':
        setPendingTransfer(outcome);
        setNote(`${outcome.combo} 已分配给「${shortcutActionLabel(outcome.from)}」`);
        return;
      case 'accepted':
        update(outcome.bindings, outcome.edit);
        setRecording(null);
        setNote(`已设置 ${outcome.combo}`);
        return;
    }
  };

  const onDialogKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      if (recording) { setRecording(null); setPendingTransfer(null); }
      else onClose();
      return;
    }
    if (event.key !== 'Tab') return;
    const root = dialogRef.current;
    if (!root) return;
    const focusable = [...root.querySelectorAll<HTMLElement>('button, input, [tabindex]:not([tabindex="-1"])')]
      .filter((element) => !element.hasAttribute('disabled'));
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  };

  return <div
    role="presentation"
    data-shortcut-reference
    data-shortcut-reference-variant={variant}
    className={cn('grid place-items-center bg-black/45 p-4', variant === 'embedded' ? 'absolute inset-0 z-[60]' : 'fixed inset-0 z-[200]')}
    style={{ pointerEvents: 'auto' }}
    onMouseDown={(event) => { if (event.target === event.currentTarget && !recording) onClose(); }}
  >
    <section
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-labelledby="shortcut-reference-title"
      data-shortcut-recording={recording ? 'true' : undefined}
      className="flex max-h-[min(78vh,720px)] w-full max-w-[720px] flex-col overflow-hidden rounded-2xl border border-line bg-panel shadow-2xl"
      onKeyDown={onDialogKeyDown}
    >
      <header className="flex items-center gap-3 border-b border-line px-4 py-3">
        <div className="min-w-0 flex-1">
          <h2 id="shortcut-reference-title" className="m-0 text-[15px] font-semibold text-heading">{t(`快捷键参考`)}</h2>
          <p className="m-0 mt-0.5 text-[11.5px] text-fg-3">{t(`搜索或直接点按键录入；Esc 取消录入，再按一次关闭。`)}</p>
        </div>
        <span className="shrink-0 rounded-md bg-sunken px-2 py-1 text-[11px] text-fg-3">{t(`${referenceShortcutLabel()} 开关`)}</span>
        <button type="button" aria-label={t("关闭快捷键参考")} onClick={onClose} className="grid size-8 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><X size={16} /></button>
      </header>
      <label className="mx-4 mt-3 flex h-9 items-center gap-2 rounded-lg border border-line bg-sheet px-3 focus-within:border-brand">
        <Search size={14} className="shrink-0 text-fg-3" />
        <input
          ref={searchRef}
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={t("搜索操作或快捷键…")}
          aria-label={t("搜索快捷键")}
          className="min-w-0 flex-1 bg-transparent text-[12.5px] text-fg outline-none placeholder:text-fg-3"
        />
        {query && <button type="button" aria-label={t("清除搜索")} onClick={() => { setQuery(''); searchRef.current?.focus(); }} className="text-[11px] text-fg-3 hover:text-fg">{t(`清除`)}</button>}
      </label>
      <div className="px-4 pt-3">
        <KeybindingsConflictNotice
          conflict={conflict}
          replayConflicts={replayConflicts}
          resolutions={resolutions}
          onReload={reloadFromFile}
          onRetry={retrySave}
          onChooseResolution={chooseResolution}
          onApplyResolutions={applyResolutions}
        />
      </div>
      <div className="min-h-0 flex-1 overflow-auto px-4 pb-3" data-shortcut-reference-list>
        {groups.map(([group, items]) => <section key={group} aria-label={group} className="mt-3 first:mt-0">
          <h3 className="m-0 mb-1.5 px-1 text-[11.5px] font-semibold text-fg-3">{group}</h3>
          <div className="grid gap-0.5">
            {items.map((item) => {
              const combos = bindings[item.action];
              const isDefault = sameBindings(combos, defaults[item.action]);
              const issue = bindingIssues(item.action, bindings)[0] ?? null;
              return <div key={item.action} data-reference-row={item.action} className="flex flex-wrap items-center gap-2 rounded-lg px-1 py-1.5 hover:bg-hover">
                <div className="min-w-[150px] flex-1 text-[12.5px] text-fg">
                  {item.label}{item.hint && <small className="ml-1.5 text-[11px] text-fg-3">{item.hint}</small>}
                  {issue && <span
                    data-reference-conflict={issue.kind}
                    title={describeBindingIssue(issue)}
                    className="ml-1.5 rounded-md bg-danger-soft px-1.5 py-0.5 align-middle text-[10.5px] text-danger"
                  >{t("冲突")}</span>}
                </div>
                <div className="flex min-w-[150px] flex-wrap items-center justify-end gap-0.5">
                  {combos.length === 0 && <span className="px-2 text-[11.5px] text-fg-3">{t(`未设置`)}</span>}
                  {combos.map((combo, index) => {
                    const target = { action: item.action, bindingIndex: index };
                    const active = recording?.action === item.action && recording.bindingIndex === index;
                    return <span key={`${combo}-${index}`} className="flex items-center gap-0.5 rounded-md bg-surface px-1 shadow-[inset_0_0_0_1px_var(--line)]">
                      <button
                        type="button"
                        data-shortcut-recorder={active ? '' : undefined}
                        data-reference-recording={active ? 'true' : undefined}
                        onClick={() => { setPendingTransfer(null); setRecording(active ? null : target); setNote(''); }}
                        onKeyDown={(event) => { if (active) record(target, event); }}
                        onBlur={() => { if (active) setRecording(null); }}
                        aria-label={t(`修改「${item.label}」的第 ${index + 1} 组快捷键`)}
                        className={cn('flex h-6 items-center gap-1 rounded px-1.5 text-[11.5px]', active ? 'bg-brand-soft text-fg shadow-[inset_0_0_0_1px_var(--brand)]' : 'text-fg-3 hover:text-fg')}
                      >
                        {active ? t("按下新组合键…") : combo.split('+').map((key, keyIndex) => <Kbd key={`${key}-${keyIndex}`}>{key}</Kbd>)}
                      </button>
                      <button
                        type="button"
                        title={t("清除这组快捷键")}
                        aria-label={t(`清除「${item.label}」的第 ${index + 1} 组快捷键`)}
                        onClick={() => {
                          const next = combos.filter((_, currentIndex) => currentIndex !== index);
                          update(
                            { ...bindings, [item.action]: next },
                            next.length
                              ? { kind: 'set', action: item.action, bindings: next }
                              : { kind: 'delete', action: item.action },
                          );
                          setNote(next.length ? '已清除这组按键' : '已清除最后一组按键，这个操作现在没有快捷键');
                        }}
                        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"
                      ><X size={11} /></button>
                    </span>;
                  })}
                  <button
                    type="button"
                    data-shortcut-recorder={recording?.action === item.action && recording.bindingIndex === null ? '' : undefined}
                    onClick={() => { setPendingTransfer(null); setRecording(recording?.action === item.action && recording.bindingIndex === null ? null : { action: item.action, bindingIndex: null }); setNote(''); }}
                    onKeyDown={(event) => { if (recording?.action === item.action && recording.bindingIndex === null) record({ action: item.action, bindingIndex: null }, event); }}
                    onBlur={() => { if (recording?.action === item.action && recording.bindingIndex === null) setRecording(null); }}
                    aria-label={t(`为「${item.label}」添加快捷键`)}
                    title={t("添加另一组快捷键")}
                    className={cn('grid h-6 min-w-6 place-items-center rounded-md px-1 text-fg-3 hover:bg-hover hover:text-fg', recording?.action === item.action && recording.bindingIndex === null && 'bg-brand-soft text-fg')}
                  >{recording?.action === item.action && recording.bindingIndex === null ? t("按键…") : <Plus size={13} />}</button>
                </div>
                <button
                  type="button"
                  title={t("恢复默认")}
                  aria-label={t(`恢复「${item.label}」的默认快捷键`)}
                  disabled={isDefault}
                  onClick={() => restoreAction(item.action)}
                  className="grid size-6 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg disabled:invisible"
                ><RotateCcw size={12} /></button>
              </div>;
            })}
          </div>
        </section>)}
        {visible.length === 0 && <p role="status" className="m-0 px-2 py-6 text-center text-[12px] text-fg-3">{t(`没有匹配的快捷键`)}</p>}
      </div>
      <footer className="flex flex-wrap items-center gap-2 border-t border-line px-4 py-2.5 text-[11.5px] text-fg-3">
        <span role="status" className="min-w-0 flex-1">{note || t("点按键开始录入。Esc 取消，Backspace 或 Delete 清除当前绑定。")}</span>
        {conflicts.length > 0 && <span data-reference-conflict-summary className="text-danger">{t(`${conflicts.length} 项快捷键冲突`)}</span>}
        {pendingTransfer && <button
          type="button"
          onClick={() => {
            const next = transferShortcutBinding(pendingTransfer.target, pendingTransfer.combo, pendingTransfer.from, bindings);
            update(next, { kind: 'reset-all', defaults: next });
            setPendingTransfer(null);
            setRecording(null);
            setNote(`已将 ${pendingTransfer.combo} 从「${shortcutActionLabel(pendingTransfer.from)}」转移到「${shortcutActionLabel(pendingTransfer.target.action)}」`);
          }}
          className="rounded-md bg-danger-soft px-2 py-1 text-danger hover:bg-danger/15"
        >{t("确认转移绑定")}</button>}
        {recording && <button
          type="button"
          data-cancel-recording
          onClick={() => { setRecording(null); setPendingTransfer(null); setNote('已取消录入'); }}
          className="text-fg-2 hover:text-fg"
        >{t("取消录入")}</button>}
        {changed && <button
          type="button"
          onClick={() => { update(defaults, { kind: 'reset-all', defaults }); setRecording(null); setNote('已全部恢复默认'); }}
          className="text-fg-2 hover:text-fg"
        >{t("全部恢复默认")}</button>}
      </footer>
    </section>
  </div>;
}
