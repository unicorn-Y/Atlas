import { t } from '../../services/i18n';
import { useState } from 'react';
import { Download, LoaderCircle, Upload } from 'lucide-react';
import { api } from '../../services/api';

type PreviewRow = {
  key: string;
  category: string;
  id: string;
  version: string;
  status: 'new' | 'same' | 'conflict';
  conflict: boolean;
  preselect: Resolution;
  resolution: Resolution;
  mergeable: boolean;
  executable: boolean;
};
type Resolution = 'use-remote' | 'merge' | 'keep-local';
type Preview = {
  package_hash: string;
  preview_hash: string;
  items: PreviewRow[];
  counts: { new: number; same: number; conflict: number; applying: number };
};

const CONTENT_CATEGORIES = [
  'skills', 'plugins', 'custom_commands', 'mcp_servers', 'hooks', 'subagents', 'preferences',
] as const;

const RESOLUTION_LABEL: Record<Resolution, string> = {
  'use-remote': t('用对方版本覆盖'),
  merge: t('合并（只追加）'),
  'keep-local': t('保留本机版本'),
};

function download(name: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = name;
  anchor.click();
  URL.revokeObjectURL(url);
}

/**
 * Content-level sync (not just the metadata inventory): export real skill,
 * command, agent, plugin, MCP, hook and preference content, preview it against
 * this device with a per-item merge preselection, then apply the chosen rows.
 * Secrets never travel: MCP env/header values and plugin config values stay local.
 */
export default function ExtensionContentSync({
  apiBaseUrl, onToast,
}: { apiBaseUrl: string; onToast: (text: string) => void }) {
  const [bundle, setBundle] = useState<Record<string, unknown> | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [resolutions, setResolutions] = useState<Record<string, Resolution>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const exportContent = async () => {
    setBusy(true); setError('');
    try {
      const result = await api<Record<string, unknown>>(
        apiBaseUrl, '/api/settings/sync/content/export',
        { method: 'POST', json: { categories: CONTENT_CATEGORIES } },
      );
      download(`atlas-content-sync-${new Date().toISOString().slice(0, 10)}.json`,
        JSON.stringify(result, null, 2));
      onToast(t('已导出扩展内容包（不含凭据值）'));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally { setBusy(false); }
  };

  const chooseBundle = async (file: File | undefined) => {
    if (!file) return;
    setBusy(true); setError(''); setPreview(null);
    try {
      const parsed = JSON.parse(await file.text()) as Record<string, unknown>;
      setBundle(parsed);
      const result = await api<Preview>(
        apiBaseUrl, '/api/settings/sync/content/preview',
        { method: 'POST', json: { package: parsed, resolutions: {} } },
      );
      const chosen: Record<string, Resolution> = {};
      for (const row of result.items) chosen[row.key] = row.resolution;
      setResolutions(chosen);
      setPreview(result);
      onToast(t(`已比较 ${result.items.length} 项，冲突 ${result.counts.conflict} 项`));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally { setBusy(false); }
  };

  const applyContent = async () => {
    if (!bundle) return;
    setBusy(true); setError('');
    try {
      // Re-preview with the chosen resolutions: the preview hash is bound to
      // the package, local content and every choice, so a stale apply refuses.
      const fresh = await api<Preview>(
        apiBaseUrl, '/api/settings/sync/content/preview',
        { method: 'POST', json: { package: bundle, resolutions } },
      );
      const result = await api<{ counts: Record<string, number> }>(
        apiBaseUrl, '/api/settings/sync/content/apply',
        { method: 'POST', json: { package: bundle, resolutions, preview_hash: fresh.preview_hash } },
      );
      setPreview(null);
      setBundle(null);
      onToast(t(`已应用 ${result.counts.applied} 项，合并 ${result.counts.merged} 项，保留本机 ${result.counts.conflicts} 项`));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally { setBusy(false); }
  };

  const conflicts = preview?.items.filter((row) => row.conflict) ?? [];
  return <section aria-label={t('扩展内容同步')} style={{ marginTop: 20, paddingTop: 16, borderTop: '1px solid var(--line)' }}>
    <h3 style={{ margin: 0, fontSize: 14 }}>{t('扩展内容同步（跨设备）')}</h3>
    <p style={{ margin: '4px 0 10px', fontSize: 12, color: 'var(--fg-3)' }}>
      {t('导出技能、命令、子 Agent、插件、MCP、Hooks 与偏好的实际内容；导入时逐项预选合并或保留本机，凭据值不会离开本机。')}
    </p>
    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
      <button type="button" disabled={busy} onClick={() => void exportContent()}>
        {busy ? <LoaderCircle size={14} /> : <Download size={14} />} {t('导出内容包')}
      </button>
      <label>
        <span style={{ marginRight: 6, fontSize: 12 }}>{t('选择另一设备的内容包')}</span>
        <input type="file" accept="application/json,.json" disabled={busy}
          onChange={(event) => { void chooseBundle(event.target.files?.[0]); event.target.value = ''; }} />
      </label>
      <Upload size={14} aria-hidden />
    </div>
    {error && <p role="alert" style={{ margin: '8px 0 0', fontSize: 12, color: 'var(--danger)' }}>{error}</p>}
    {preview && <>
      <p style={{ margin: '10px 0 6px', fontSize: 12.5 }}>
        {t(`新增 ${preview.counts.new} 项，相同 ${preview.counts.same} 项，冲突 ${preview.counts.conflict} 项。`)}
      </p>
      {conflicts.length > 0 && <ul style={{ listStyle: 'none', padding: 0, margin: '0 0 10px' }}>
        {conflicts.map((row) => <li key={row.key} style={{ display: 'flex', gap: 8, alignItems: 'center', margin: '3px 0' }}>
          <span style={{ flex: 1, fontSize: 12 }}>{row.category} · {row.id}{row.executable ? t('（可执行内容）') : ''}</span>
          <select aria-label={t(`冲突处理 ${row.key}`)} value={resolutions[row.key] ?? row.resolution}
            onChange={(event) => setResolutions((current) => ({
              ...current, [row.key]: event.target.value as Resolution,
            }))}>
            {row.mergeable && <option value="merge">{RESOLUTION_LABEL.merge}</option>}
            <option value="keep-local">{RESOLUTION_LABEL['keep-local']}</option>
            <option value="use-remote">{RESOLUTION_LABEL['use-remote']}</option>
          </select>
        </li>)}
      </ul>}
      <button type="button" disabled={busy} onClick={() => void applyContent()}>
        {busy ? <LoaderCircle size={14} /> : <Upload size={14} />} {t('应用所选内容')}
      </button>
    </>}
  </section>;
}