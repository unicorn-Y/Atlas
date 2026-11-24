import { useEffect, useState } from 'react';
import TerminalWorkspace from './terminal/TerminalWorkspace';

/**
 * Inspector "terminal" tab.
 *
 * The public interface is unchanged (Inspector mounts it with conversation,
 * cwd, active, `!command` and send-to-Atlas). It now delegates the actual
 * multi-tab UI to `terminal/TerminalWorkspace`, and keeps one workspace per
 * conversation mounted so switching conversation tabs does not end a shell.
 */
export default function TerminalPanel({ conversationId, cwd, active, command, onSendToAtlas }: {
  cwd: string; active: boolean; conversationId: string;
  /** A command typed as `!cmd` in the composer; runs once the shell is ready. */
  command?: { id: string; text: string } | null;
  onSendToAtlas: (text: string) => void;
}) {
  const [sessions, setSessions] = useState<Array<{ conversationId: string; cwd: string }>>(() =>
    conversationId ? [{ conversationId, cwd }] : []);

  useEffect(() => {
    if (!conversationId) return;
    setSessions((current) => {
      const existing = current.find((session) => session.conversationId === conversationId);
      if (!existing) return [...current, { conversationId, cwd }];
      if (existing.cwd === cwd) return current;
      return current.map((session) => session.conversationId === conversationId ? { ...session, cwd } : session);
    });
  }, [conversationId, cwd]);

  if (!conversationId) {
    return <div className="h-full min-h-0">
      <TerminalWorkspace bufferScope="draft" cwd={cwd} active={active} command={command} onSendToAtlas={onSendToAtlas} />
    </div>;
  }

  const renderedSessions = sessions.some((session) => session.conversationId === conversationId)
    ? sessions.map((session) => session.conversationId === conversationId ? { ...session, cwd } : session)
    : [...sessions, { conversationId, cwd }];
  return <div className="h-full min-h-0">
    {renderedSessions.map((session) => <div key={session.conversationId} className="h-full min-h-0" hidden={session.conversationId !== conversationId}>
      <TerminalWorkspace bufferScope={session.conversationId} cwd={session.cwd}
        active={active && session.conversationId === conversationId}
        command={session.conversationId === conversationId ? command : null}
        onSendToAtlas={onSendToAtlas} />
    </div>)}
  </div>;
}