import { useState } from 'react';
import { t } from '../services/i18n';
import { openWorkspaceFileInEditor } from './remote/editorTarget';

const EDITORS = [
  { id: 'vscode', label: 'VS Code' },
  { id: 'cursor', label: 'Cursor' },
  { id: 'vscode-insiders', label: 'VS Code Insiders' },
] as const;

/**
 * Context-menu actions for opening one workspace file in an IDE.
 *
 * For `ssh://` workspaces it resolves a VS Code Remote URI through
 * `/api/workspace/remote-editor` instead of passing a local path to the
 * desktop IPC (which cannot see remote files).
 */
export default function RemoteConnectionEditorMenu({ apiBaseUrl, workspace, path, onToast }: {
  apiBaseUrl: string;
  workspace: string;
  path: string;
  onToast?: (text: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const remote = workspace.startsWith('ssh://');
  const bridge = window.atlasDesktop;
  if (!remote && !bridge?.openFileInEditor) return null;

  const open = async (editor: typeof EDITORS[number]['id']) => {
    setBusy(true); setError('');
    try {
      const result = await openWorkspaceFileInEditor(apiBaseUrl, workspace, path, editor, bridge);
      if (result.copied) onToast?.(t(`已复制远程编辑器链接，可在 ${EDITORS.find((item) => item.id === editor)?.label ?? editor} 中打开`));
      else onToast?.(t(`已在 ${{ vscode: 'VS Code', cursor: 'Cursor', 'vscode-insiders': 'VS Code Insiders' }[editor]} 中打开 ${path}`));
    } catch (exc) {
      const message = exc instanceof Error ? exc.message : String(exc);
      setError(message);
      onToast?.(t(`在编辑器中打开 ${path} 失败：${message}`));
    } finally {
      setBusy(false);
    }
  };

  return <div role="menu" aria-label={t(`${path} 编辑器操作`)} className="grid gap-0.5">
    {EDITORS.map((editor) => <button key={editor.id} type="button" role="menuitem" disabled={busy}
      onClick={() => void open(editor.id)}
      className="rounded-md px-2.5 py-1.5 text-left text-[12px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50">
      {t(`在 ${editor.label} 中打开`)}
    </button>)}
    {remote && <span className="px-2.5 text-[10.5px] text-fg-3">{t('通过 SSH Remote 打开远端文件，需要本机安装对应编辑器。')}</span>}
    {error && <span role="alert" className="px-2.5 text-[10.5px] text-danger">{error}</span>}
  </div>;
}
