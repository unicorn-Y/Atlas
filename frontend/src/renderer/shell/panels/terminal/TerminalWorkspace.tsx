import { t } from '../../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import { Plus, Radio, X } from 'lucide-react';
import { backend } from '../../../store/useAtlasStore';
import { cn } from '../../../ui/cn';
import { isSubmitEnter } from '../../../ui/inputModality';
import { createShortcutRegistry, installShortcutListener, useShortcuts } from '../../../hooks/useShortcuts';
import JobAttachmentView from './JobAttachmentView';
import JobPicker from './JobPicker';
import PtyTerminalView from './PtyTerminalView';
import {
  addTab, closeTab, createJobTab, createPtyTab, hasJobTab, nextPtyIndex, renameTab,
  type TerminalTab, type TerminalTabState,
} from './tabModel';
import { TerminalPtyClient, type AttachableJob } from './terminalClient';
import { queueGuidedTerminalDelivery } from './guidedTerminalDelivery';

export interface TerminalWorkspaceProps {
  cwd: string;
  active: boolean;
  /** Distinguishes conversation buffers; used for draft terminals too. */
  bufferScope?: string;
  command?: { id: string; text: string } | null;
  onSendToAtlas: (text: string) => void;
}

function firstTab(): TerminalTabState {
  const tab = createPtyTab(1);
  return { tabs: [tab], activeId: tab.id };
}

export interface SshWorkspaceTarget {
  host: string;
  path: string;
}

/** Parse `ssh://alias/absolute/path`; credentials/ports are rejected by the backend. */
export function sshWorkspaceTarget(cwd: string): SshWorkspaceTarget | null {
  if (!cwd.startsWith('ssh://')) return null;
  try {
    const parsed = new URL(cwd);
    const host = parsed.hostname;
    const path = decodeURIComponent(parsed.pathname || '');
    if (!host || !path.startsWith('/')) return { host, path: '' };
    return { host, path };
  } catch {
    return { host: '', path: '' };
  }
}

/**
 * Multi-tab terminal surface.
 *
 * Tabs are either interactive shells (xterm + PTY bridge) or attached
 * JobEngine jobs. Inactive tabs stay mounted so switching away does not kill a
 * shell; closing a shell tab unmounts its view, which terminates the process
 * tree on the backend.
 *
 * For an `ssh://` workspace the PTY bridge starts the local OpenSSH client and
 * changes into the remote path, so `cwd` is the remote directory (not a local one).
 */
export default function TerminalWorkspace({
  cwd, active, bufferScope = 'draft', command, onSendToAtlas,
}: TerminalWorkspaceProps) {
  const [state, setState] = useState<TerminalTabState>(firstTab);
  const [renaming, setRenaming] = useState<{ id: string; draft: string } | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [commandOwner, setCommandOwner] = useState<{ id: string; tabId: string } | null>(null);
  const [pendingCommandId, setPendingCommandId] = useState('');
  const seenCommand = useRef('');
  const previousCwd = useRef(cwd);
  const client = useRef<TerminalPtyClient | null>(null);
  if (!client.current) client.current = new TerminalPtyClient(backend.apiBaseUrl);
  const remote = sshWorkspaceTarget(cwd);
  const remoteInvalid = Boolean(remote && (!remote.host || !remote.path));
  const tabLabel = (tab: TerminalTab) => remote && !remoteInvalid && tab.kind === 'pty'
    ? `${tab.title} · ${remote.host}`
    : tab.title;

  useEffect(() => {
    if (previousCwd.current === cwd) return;
    previousCwd.current = cwd;
    setState(firstTab());
    setRenaming(null);
    setCommandOwner(null);
    setPendingCommandId('');
  }, [cwd]);

  useEffect(() => {
    if (!command || seenCommand.current === command.id) return;
    seenCommand.current = command.id;
    setState((current) => (current.activeId
      ? current
      : addTab(current, createPtyTab(nextPtyIndex(current)))));
    setPendingCommandId(command.id);
  }, [command?.id]);

  useEffect(() => {
    if (!pendingCommandId || !state.activeId) return;
    const current = state.tabs.find((tab) => tab.id === state.activeId);
    if (current?.kind === 'job') {
      const shell = state.tabs.find((tab) => tab.kind === 'pty');
      if (shell) setState((value) => ({ ...value, activeId: shell.id }));
      return;
    }
    setCommandOwner({ id: pendingCommandId, tabId: state.activeId });
    setPendingCommandId('');
  }, [pendingCommandId, state.activeId, state.tabs]);

  useEffect(() => {
    if (!commandOwner || !command || commandOwner.id !== command.id) return;
    queueGuidedTerminalDelivery(`${bufferScope}:${commandOwner.tabId}`, `${command.text}\r`);
    setCommandOwner(null);
  }, [bufferScope, command, commandOwner]);

  const addPty = () => {
    setState((current) => addTab(current, createPtyTab(nextPtyIndex(current))));
  };
  const closeById = (id: string) => {
    setState((current) => closeTab(current, id));
    if (renaming?.id === id) setRenaming(null);
  };
  const closeActive = () => {
    if (state.activeId) closeById(state.activeId);
  };

  const actions = useRef({ addPty, closeActive });
  actions.current = { addPty, closeActive };
  const shortcuts = useRef(createShortcutRegistry()).current;
  useShortcuts([
    { id: 'terminal.workspace.new-tab', combo: ['Ctrl+Shift+T'], description: t("新建终端标签"), handler: () => actions.current.addPty() },
    { id: 'terminal.workspace.close-tab', combo: ['Ctrl+Shift+X'], description: t("关闭当前终端标签"), handler: () => actions.current.closeActive() },
  ], { enabled: active, registry: shortcuts });
  useEffect(() => {
    if (!active || typeof window === 'undefined') return;
    return installShortcutListener(shortcuts, window as unknown as Parameters<typeof installShortcutListener>[1]);
  }, [active, shortcuts]);

  const attachJob = (job: AttachableJob) => {
    setState((current) => {
      if (hasJobTab(current, job.id)) return { ...current, activeId: `job-${job.id}` };
      return addTab(current, createJobTab(job.id, job.title));
    });
    setPickerOpen(false);
  };
  const attachedIds = new Set(state.tabs.filter((tab) => tab.kind === 'job').map((tab) => tab.jobId ?? ''));

  const commitRename = () => {
    if (!renaming) return;
    setState((current) => renameTab(current, renaming.id, renaming.draft));
    setRenaming(null);
  };

  return <div className="flex h-full min-h-0 flex-col gap-2" data-terminal-workspace={bufferScope}>
    <div className="flex min-h-8 items-center gap-1 border-b border-line">
      <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto" role="tablist" aria-label={t("终端标签")}>
        {state.tabs.map((tab) => <div key={tab.id}
          className={cn('flex shrink-0 items-center rounded-t-md', state.activeId === tab.id ? 'bg-overlay text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}>
          {renaming?.id === tab.id
            ? <input autoFocus value={renaming.draft} aria-label={t(`重命名 ${tab.title}`)}
              onChange={(event) => setRenaming({ id: tab.id, draft: event.target.value })}
              onKeyDown={(event) => {
                if (isSubmitEnter(event)) { event.preventDefault(); commitRename(); }
                if (event.key === 'Escape') { event.preventDefault(); setRenaming(null); }
              }}
              onBlur={commitRename}
              className="w-32 bg-transparent px-2 py-1 text-[11.5px] text-fg outline-none ring-1 ring-brand" />
            : <button type="button" role="tab" data-terminal-tab data-terminal-tab-id={tab.id}
              data-terminal-tab-kind={tab.kind} aria-selected={state.activeId === tab.id}
              onClick={() => setState((current) => ({ ...current, activeId: tab.id }))}
              onDoubleClick={() => setRenaming({ id: tab.id, draft: tab.title })}
              onKeyDown={(event) => {
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                event.preventDefault();
                const buttons = Array.from(event.currentTarget.closest('[role="tablist"]')?.querySelectorAll<HTMLButtonElement>('[data-terminal-tab]') ?? []);
                const index = buttons.indexOf(event.currentTarget);
                const target = buttons[(index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length];
                target?.focus();
                const nextId = target?.getAttribute('data-terminal-tab-id');
                if (nextId) setState((current) => ({ ...current, activeId: nextId }));
              }}
              title={t(`${tabLabel(tab)}（双击重命名）`)} className="max-w-40 truncate px-2 py-1 text-[11.5px]">
              {tab.kind === 'job' && <Radio size={10} className="mr-1 inline text-brand" />}
              {tabLabel(tab)}
            </button>}
          <button type="button" aria-label={t(`关闭 ${tabLabel(tab)}`)} title={t(`关闭 ${tabLabel(tab)}${tab.kind === 'pty' ? '（结束其进程树）' : '（仅取消附着）'}`)}
            onClick={() => closeById(tab.id)}
            className="mr-1 grid size-5 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
        </div>)}
      </div>
      <button type="button" aria-label={t("新建终端")} title={t("新建终端（Ctrl+Shift+T）")} onClick={addPty}
        className="ml-auto grid size-7 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><Plus size={14} /></button>
      <button type="button" aria-label={t("附着后台作业")} title={t("附着 JobEngine 后台作业输出")} aria-expanded={pickerOpen}
        onClick={() => setPickerOpen((value) => !value)}
        className={cn('grid size-7 shrink-0 place-items-center rounded-md hover:bg-hover hover:text-fg', pickerOpen ? 'bg-overlay text-fg' : 'text-fg-3')}><Radio size={14} /></button>
    </div>
    {pickerOpen && <JobPicker client={client.current} attachedIds={attachedIds}
      onAttach={attachJob} onClose={() => setPickerOpen(false)} />}
    {remote && (remoteInvalid
      ? <p role="alert" data-terminal-remote-error className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[11.5px] text-danger">
          {t("SSH 工作区地址无效：需要形如")} <code>{t(`ssh://主机别名/绝对/远程路径`)}</code>{t("。远程终端无法启动。")}
        </p>
      : <p role="status" data-terminal-remote aria-label={t("SSH 远程终端")} className="m-0 rounded-lg bg-sunken px-3 py-2 text-[11px] text-fg-3">
          {t("SSH 远程终端 ·")} <code>{remote.host}</code> {t("· 远程 cwd")} <code>{remote.path}</code>{t("（本地 OpenSSH 客户端；远程需为 POSIX 登录 shell，暂不支持远程 Windows）")}
        </p>)}
    <div className="min-h-0 flex-1">
      {state.tabs.map((tab: TerminalTab) => {
        const isActive = state.activeId === tab.id;
        return <div key={tab.id} role="tabpanel" aria-label={tabLabel(tab)} hidden={!isActive} className="h-full min-h-0" data-terminal-panel={tab.id}>
          {tab.kind === 'job' && tab.jobId
            ? <JobAttachmentView jobId={tab.jobId} active={active && isActive} />
            : <PtyTerminalView key={`${bufferScope}:${tab.id}`} cwd={cwd} active={active && isActive}
              deliveryKey={`${bufferScope}:${tab.id}`}
              onSendToAtlas={onSendToAtlas} />}
        </div>;
      })}
      {!state.tabs.length && <div className="grid h-full place-items-center text-[13px] text-fg-3">
        {t("终端已全部关闭。")}<button type="button" onClick={addPty} className="ml-1 text-brand underline">{t(`新建终端`)}</button>
      </div>}
    </div>
  </div>;
}
