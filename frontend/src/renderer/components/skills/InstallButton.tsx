import { localizeTable, t } from '../../services/i18n';
import { useState } from 'react';
import { AlertTriangle, Check, Download, LoaderCircle } from 'lucide-react';
import { Button } from '../../ui/Button';
import { installSkill, isMarketConflictError, type InstallScope } from '../../services/skillsMarketApi';

/** 409 冲突时弹出的中文确认框：说明同名冲突，由用户决定是否覆盖安装。 */
export function ConflictDialog({ name, busy, onCancel, onOverwrite }: {
  name: string;
  busy?: boolean;
  onCancel: () => void;
  onOverwrite: () => void;
}) {
  return <div role="dialog" aria-modal="true" aria-label={t("同名技能冲突")} className="fixed inset-0 z-50 grid place-items-center bg-[color-mix(in_srgb,var(--heading)_32%,transparent)] p-6"
    onClick={(event) => { if (event.target === event.currentTarget) onCancel(); }}>
    <div className="w-full max-w-[400px] rounded-2xl bg-overlay p-5 ring-1 ring-line shadow-pop">
      <h3 className="m-0 flex items-center gap-2 text-[15px] font-semibold text-heading"><AlertTriangle size={17} className="text-danger" />{t("已有一个同名的技能")}</h3>
      <p className="mb-4 mt-2 text-[13px] leading-relaxed text-fg-2">{t(`
 本地已经安装过「${name}」。默认不会动它。如果你确认要用市场里的版本替换本地文件，可以选择覆盖安装；本地版本会被替换，操作前请确认它没有你自己的修改。
 `)}</p>
      <div className="flex justify-end gap-2">
        <Button variant="ghost" disabled={busy} onClick={onCancel}>{t(`先不装了`)}</Button>
        <Button variant="danger" disabled={busy} onClick={onOverwrite}>
          {busy ? <LoaderCircle className="animate-spin" /> : null}{t("覆盖安装")}
        </Button>
      </div>
    </div>
  </div>;
}

const SCOPE_LABEL: Record<InstallScope, string> = localizeTable({ user: '装到用户目录', project: '装到当前项目' });

/** 安装按钮：处理忙碌、失败重试与 409 同名冲突（冲突弹中文确认框后可覆盖安装）。 */
export default function InstallButton({ apiBaseUrl, source, id, scope, onInstalled, size = 'md' }: {
  apiBaseUrl: string;
  source: string;
  id: string;
  scope: InstallScope;
  onInstalled?: (id: string) => void;
  size?: 'sm' | 'md';
}) {
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState(false);
  const [confirmInstall, setConfirmInstall] = useState(false);
  const [overrideSourcePolicy, setOverrideSourcePolicy] = useState(false);

  const run = async (overwrite: boolean, overridePolicy = overrideSourcePolicy) => {
    setBusy(true);
    setError('');
    try {
      await installSkill(apiBaseUrl, { source, id, scope, overwrite, override_source_policy: overridePolicy });
      setDone(true);
      setConflict(false);
      setConfirmInstall(false);
      onInstalled?.(id);
    } catch (cause) {
      if (isMarketConflictError(cause)) { setConflict(true); setError(''); }
      else setError(cause instanceof Error ? cause.message : t("安装没有成功，请稍后再试。"));
    } finally { setBusy(false); }
  };

  if (done) return <span className="inline-flex h-7 items-center gap-1.5 rounded-lg bg-ok-soft px-2.5 text-[12px] text-ok" aria-live="polite"><Check size={14} />{t("已安装")}</span>;
  return <>
    <Button variant={size === 'sm' ? 'secondary' : 'primary'} size={size} disabled={busy} title={SCOPE_LABEL[scope]}
      onClick={() => { setOverrideSourcePolicy(false); setConfirmInstall(true); }}>
      {busy ? <LoaderCircle className="animate-spin" /> : <Download />}{busy ? t("正在安装…") : size === 'sm' ? t("安装") : t("安装技能")}
    </Button>
    {error && <span role="alert" className="text-[12px] text-danger">{error}</span>}
    {confirmInstall && <div role="dialog" aria-modal="true" aria-label={t("确认安装技能")} className="fixed inset-0 z-50 grid place-items-center bg-[color-mix(in_srgb,var(--heading)_32%,transparent)] p-6">
      <section className="grid w-full max-w-[430px] gap-3 rounded-2xl bg-overlay p-5 ring-1 ring-line shadow-pop">
        <h3 className="m-0 text-[15px] font-semibold text-heading">{t(`确认安装「${id}」`)}</h3>
        <p className="m-0 text-[13px] leading-relaxed text-fg-2">{t(`${SCOPE_LABEL[scope]}。安装后技能文件会写入所选目录。`)}</p>
        <label className="flex items-start gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={overrideSourcePolicy} onChange={(event) => setOverrideSourcePolicy(event.target.checked)} />
          <span>{t(`本次允许市场来源创建/加载（仅覆盖本次创建策略，不修改已保存的来源策略）`)}</span></label>
        {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
        <div className="flex justify-end gap-2"><Button variant="ghost" disabled={busy} onClick={() => setConfirmInstall(false)}>{t(`取消`)}</Button>
          <Button variant="primary" disabled={busy} onClick={() => void run(false, overrideSourcePolicy)}>{busy ? <><LoaderCircle className="animate-spin" />{t("正在安装…")}</> : t("确认安装")}</Button></div>
      </section>
    </div>}
    {conflict && <ConflictDialog name={id} busy={busy} onCancel={() => setConflict(false)} onOverwrite={() => void run(true)} />}
  </>;
}