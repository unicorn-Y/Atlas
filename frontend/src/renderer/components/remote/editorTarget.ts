/**
 * Remote editor target resolution shared by the renderer.
 *
 * SSH workspaces cannot be opened with a local absolute path: the desktop IPC
 * rejects them. The backend resolves the workspace alias and remote path into
 * a `vscode-remote://ssh-remote+<alias>/<path>` URI; this client helper posts
 * that request and hands the URI to the OS protocol handler.
 */

export interface RemoteEditorTarget {
  kind: 'ssh-remote' | 'local';
  editor: string;
  editor_label?: string;
  workspace: string;
  path: string;
  host: string | null;
  remote_path: string | null;
  uri: string;
  command?: string[] | null;
}

export interface RemoteEditorBridge {
  openExternal?(url: string): Promise<boolean>;
  openFileInEditor?(editor: string, workspacePath: string, filePath: string): Promise<void>;
}

const SSH_WORKSPACE = /^ssh:\/\/([^/]+)(\/.*)$/;
const REMOTE_EDITORS = new Set(['vscode', 'cursor', 'vscode-insiders']);

/** Build a VS Code Remote URI from an ssh:// alias and a workspace-relative path. */
export function buildSshRemoteUri(
  workspace: string,
  relativePath: string,
  editor = 'vscode',
): { host: string; remotePath: string; uri: string } | null {
  if (!REMOTE_EDITORS.has(editor)) return null;
  const match = SSH_WORKSPACE.exec(workspace);
  if (!match) return null;
  const host = match[1];
  const base = match[2];
  if (!host || host.includes('@') || host.includes(':') || !base.startsWith('/')) return null;
  const cleaned = relativePath.replace(/\\/g, '/');
  const segments = cleaned.split('/').filter((part) => part && part !== '.');
  if (cleaned.startsWith('/') || segments.includes('..')) return null;
  const remotePath = [base.replace(/\/+$/, '') || '/', ...segments].join('/').replace(/\/{2,}/g, '/');
  const encodedHost = encodeURIComponent(host);
  const encodedPath = remotePath.split('/').map(encodeURIComponent).join('/');
  const uri = editor === 'vscode'
    ? `vscode-remote://ssh-remote+${encodedHost}${encodedPath}`
    : editor === 'vscode-insiders'
      ? `vscode-insiders://vscode-remote/ssh-remote+${encodedHost}${encodedPath}`
      : `cursor://vscode-remote/ssh-remote+${encodedHost}${encodedPath}`;
  return { host, remotePath, uri };
}

export async function resolveRemoteEditorTarget(
  apiBaseUrl: string,
  workspace: string,
  path: string,
  editor = 'vscode',
  fetchImpl: typeof fetch = fetch,
): Promise<RemoteEditorTarget> {
  const response = await fetchImpl(`${apiBaseUrl.replace(/\/+$/, '')}/api/workspace/remote-editor`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace, path, editor }),
  });
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json() as { detail?: unknown };
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      detail = `HTTP ${response.status}`;
    }
    throw new Error(detail);
  }
  return await response.json() as RemoteEditorTarget;
}

/** Open one file through the best path for its workspace kind. */
export async function openWorkspaceFileInEditor(
  apiBaseUrl: string,
  workspace: string,
  path: string,
  editor: 'vscode' | 'cursor' | 'vscode-insiders',
  bridge: RemoteEditorBridge | undefined,
  fetchImpl: typeof fetch = fetch,
): Promise<{ target: RemoteEditorTarget; opened: 'external' | 'desktop'; copied?: boolean }> {
  if (workspace.startsWith('ssh://')) {
    let target: RemoteEditorTarget;
    try {
      target = await resolveRemoteEditorTarget(apiBaseUrl, workspace, path, editor, fetchImpl);
    } catch (error) {
      const fallback = buildSshRemoteUri(workspace, path, editor);
      if (!fallback) throw error;
      target = {
        kind: 'ssh-remote', editor, workspace, path,
        host: fallback.host, remote_path: fallback.remotePath, uri: fallback.uri,
      };
    }
    if (bridge?.openExternal) {
      const opened = await bridge.openExternal(target.uri);
      if (opened) return { target, opened: 'external' };
    }
    if (bridge && apiBaseUrl) {
      try {
        const launched = await fetchImpl(`${apiBaseUrl.replace(/\/+$/, '')}/api/workspace/remote-editor/open`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ workspace, path, editor }),
        });
        if (launched.ok) return { target, opened: 'external' };
      } catch {
        /* fall through to clipboard */
      }
    }
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(target.uri);
      return { target, opened: 'external', copied: true };
    }
    throw new Error('当前环境不能打开远程编辑器 URI');
  }
  if (!bridge?.openFileInEditor) throw new Error('当前环境不能在 IDE 中打开文件');
  const separator = workspace.includes('\\') ? '\\' : '/';
  const clean = path.split(/[\\/]/).filter((part) => part && part !== '.').join(separator);
  const full = `${workspace.replace(/[\\/]+$/, '')}${separator}${clean}`;
  await bridge.openFileInEditor(editor, workspace, full);
  return {
    target: {
      kind: 'local', editor, workspace, path,
      host: null, remote_path: null, uri: full,
    },
    opened: 'desktop',
  };
}
