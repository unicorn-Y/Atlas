import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { Boxes, LoaderCircle, PackageCheck, Trash2 } from 'lucide-react';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';

type Bundle = { name: string; description: string; skills: string[]; memory_collections: string[]; tools: string[] };
type Snapshot = { bundles: Bundle[]; loaded: { name: string; memory_collections: string[]; tools: string[] } | null };
const empty: Bundle = { name: '', description: '', skills: [], memory_collections: [], tools: [] };

async function request<T>(base: string, path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${base}/api/scenario-bundles${path}`, { ...init, headers: { 'Content-Type': 'application/json', ...init?.headers } });
  if (!response.ok) { const body = await response.json().catch(() => ({})) as { detail?: string }; throw new Error(body.detail || t(`请求失败（${response.status}）`)); }
  return response.json() as Promise<T>;
}
const split = (value: string) => value.split(/[,，\n]/).map((item) => item.trim()).filter(Boolean);
const panel = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
const field = 'h-9 w-full rounded-lg bg-sunken px-2.5 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const area = 'w-full rounded-lg bg-sunken px-2.5 py-2 text-[12.5px] leading-[1.6] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const codeChip = 'inline-block rounded-md bg-code px-1.5 py-0.5 font-mono text-[12px] text-fg-2 [overflow-wrap:anywhere]';

export default function ScenarioBundlesPanel({ apiBaseUrl, onToast, onApplySkills, onRemoveSkills }: {
  apiBaseUrl: string; onToast: (message: string) => void; onApplySkills: (names: string[]) => void; onRemoveSkills: (names: string[]) => void;
}) {
  const [snapshot, setSnapshot] = useState<Snapshot>({ bundles: [], loaded: null });
  const [form, setForm] = useState<Bundle>(empty);
  const [skillText, setSkillText] = useState(''); const [memoryText, setMemoryText] = useState(''); const [toolText, setToolText] = useState('');
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<{ name: string; active_skills: string[]; memory_collections: string[]; tools: string[]; conflicts: Array<{ type: string; name: string }> } | null>(null);
  const refresh = async () => setSnapshot(await request<Snapshot>(apiBaseUrl, ''));
  useEffect(() => { void refresh().catch((cause: Error) => onToast(cause.message)); }, [apiBaseUrl]);
  const edit = (item: Bundle) => { setForm(item); setSkillText(item.skills.join(', ')); setMemoryText(item.memory_collections.join(', ')); setToolText(item.tools.join(', ')); };
  const save = async () => {
    setBusy(true);
    try { await request(apiBaseUrl, '', { method: 'POST', body: JSON.stringify({ ...form, skills: split(skillText), memory_collections: split(memoryText), tools: split(toolText) }) }); await refresh(); onToast(t(`已保存场景包「${form.name}」`)); }
    catch (cause) { onToast((cause as Error).message); } finally { setBusy(false); }
  };
  const load = async (name: string) => {
    setBusy(true);
    try {
      const result = await request<Omit<NonNullable<typeof preview>, 'name'>>(apiBaseUrl, `/${encodeURIComponent(name)}/preview`);
      setPreview({ ...result, name });
    } catch (cause) { onToast((cause as Error).message); } finally { setBusy(false); }
  };
  const confirmLoad = async () => {
    if (!preview || preview.conflicts.length) return;
    setBusy(true);
    try {
      const result = await request<{ active_skills: string[] }>(apiBaseUrl, `/${encodeURIComponent(preview.name)}/load`, { method: 'POST' });
      onApplySkills(result.active_skills); await refresh(); onToast(t(`已加载「${preview.name}」；技能和记忆集合会用于后续对话，工具配置名称已保存在场景包中`)); setPreview(null);
    } catch (cause) { onToast((cause as Error).message); } finally { setBusy(false); }
  };
  const unload = async () => {
    setBusy(true);
    try { const previous = snapshot.loaded; await request(apiBaseUrl, '/unload', { method: 'POST' }); if (previous) onRemoveSkills(snapshot.bundles.find((item) => item.name === previous.name)?.skills ?? []); await refresh(); onToast(t("已卸载当前场景包")); }
    catch (cause) { onToast((cause as Error).message); } finally { setBusy(false); }
  };
  const remove = async (name: string) => {
    try { await request(apiBaseUrl, `/${encodeURIComponent(name)}`, { method: 'DELETE' }); await refresh(); }
    catch (cause) { onToast((cause as Error).message); }
  };

  return <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(300px,0.9fr)]">
    {preview && <div role="dialog" aria-modal="true" aria-label={t("加载场景包预览")} className="fixed inset-0 z-50 grid place-items-center bg-[color-mix(in_srgb,var(--heading)_32%,transparent)] p-4">
      <section className={cn(panel, 'grid max-h-[80vh] w-full max-w-xl gap-3 overflow-auto bg-overlay p-5 scroll-contain')}>
        <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`加载前检查：${preview.name}`)}</h2>
        <p className="m-0 text-[13px] leading-relaxed text-fg-2">{t("技能：")}{preview.active_skills.join('、') || '无'}<br />{t("记忆集合：")}{preview.memory_collections.join('、') || '无'}<br />{t("可选工具配置：")}{preview.tools.join('、') || t("默认")}</p>
        <div>
          <b className="text-[12.5px] font-medium text-fg">{t(`冲突检查`)}</b>
          {preview.conflicts.length ? <ul role="alert" className="mb-0 mt-1 grid gap-1 pl-5 text-[12.5px] text-danger">{preview.conflicts.map((item) => <li key={`${item.type}:${item.name}`}>{item.type}：{item.name}</li>)}</ul>
            : <p role="status" className="mb-0 mt-1 text-[12.5px] text-ok">{t(`没有发现缺失技能或记忆集合冲突。`)}</p>}
        </div>
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={() => setPreview(null)}>{t(`取消`)}</Button>
          <Button variant="primary" disabled={busy || !!preview.conflicts.length} onClick={() => void confirmLoad()}>{t(`确认加载`)}</Button>
        </div>
      </section>
    </div>}
    <section className={cn(panel, 'grid content-start gap-3 p-4')} aria-label={t("场景包列表")}>
      <div className="flex flex-wrap items-center gap-2">
        <Boxes size={16} className="shrink-0 text-brand" />
        <h2 className="m-0 min-w-0 flex-1 text-[15px] font-semibold text-heading">{t(`技能组与场景记忆包`)}</h2>
        {snapshot.loaded && <Button size="sm" variant="ghost" disabled={busy} onClick={() => void unload()}>{t(`卸载当前包`)}</Button>}
      </div>
      <p className="m-0 text-[12px] leading-relaxed text-fg-3">{t(`按场景组合已安装技能、记忆集合和可选工具配置。加载前会核对技能和记忆集合；技能用于后续 Agent 对话。`)}</p>
      {snapshot.loaded && <div role="status" className="rounded-xl bg-sunken p-3 text-[12.5px] text-fg-2">
        <span className="text-fg">{t("当前：")}<b className="font-medium text-heading">{snapshot.loaded.name}</b></span>
        <div className="mt-0.5">{t(`记忆集合：${snapshot.loaded.memory_collections.join('、') || '无'} · 工具：${snapshot.loaded.tools.join('、') || '默认'}`)}</div>
      </div>}
      {!snapshot.bundles.length && <div className="rounded-xl bg-sunken px-4 py-3 text-[12.5px] leading-relaxed text-fg-2">
        <b className="block text-[13px] font-medium text-fg">{t(`还没有场景包`)}</b>
        {t("右侧创建一个，或使用")} <code className={codeChip}>atlas bundle save manifest.json</code> {t("导入。")}
      </div>}
      {!!snapshot.bundles.length && <div className="overflow-hidden rounded-xl bg-sunken">
        {snapshot.bundles.map((item) => <article key={item.name} className="grid gap-2 px-3 py-3 [&+&]:shadow-[inset_0_1px_0_var(--line)]">
          <div className="flex flex-wrap items-center gap-2">
            <PackageCheck size={14} className="shrink-0 text-fg-3" />
            <strong className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={item.name}>{item.name}</strong>
            <Button size="sm" variant="secondary" disabled={busy} onClick={() => void load(item.name)}>{snapshot.loaded?.name === item.name ? t("重新加载") : t("加载")}</Button>
            <Button size="sm" variant="ghost" onClick={() => edit(item)}>{t(`编辑`)}</Button>
            <Button size="sm" variant="ghost" onClick={() => void remove(item.name)}><Trash2 />{t("删除")}</Button>
          </div>
          <p className="m-0 line-clamp-2 text-[12px] text-fg-3">{item.description || t("无描述")}</p>
          <small className="block text-[11.5px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">{t(`技能：${item.skills.join('、') || '无'} · 记忆集合：${item.memory_collections.join('、') || '无'} · 工具配置：${item.tools.join('、') || '默认'}`)}</small>
        </article>)}
      </div>}
    </section>
    <section className={cn(panel, 'grid content-start gap-3 p-4')} aria-label={t("编辑场景包")}>
      <h2 className="m-0 text-[15px] font-semibold text-heading">{snapshot.bundles.some((item) => item.name === form.name) ? t("编辑场景包") : t("新建场景包")}</h2>
      <label className="grid gap-1 text-[12px] text-fg-2">{t("名称")}<input value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} className={field} maxLength={80} /></label>
      <label className="grid gap-1 text-[12px] text-fg-2">{t("描述")}<input value={form.description} onChange={(event) => setForm({ ...form, description: event.target.value })} className={field} /></label>
      <label className="grid gap-1 text-[12px] text-fg-2">{t("技能名称（逗号分隔）")}<textarea value={skillText} onChange={(event) => setSkillText(event.target.value)} className={cn(area, 'min-h-16')} placeholder="research, python" /></label>
      <label className="grid gap-1 text-[12px] text-fg-2">{t("记忆集合（记忆库中的集合/路径）")}<textarea value={memoryText} onChange={(event) => setMemoryText(event.target.value)} className={cn(area, 'min-h-16')} placeholder={t("项目/Atlas, 偏好")} /></label>
      <label className="grid gap-1 text-[12px] text-fg-2">{t("可选工具配置名称")}<textarea value={toolText} onChange={(event) => setToolText(event.target.value)} className={cn(area, 'min-h-16')} placeholder="browser, terminal" /></label>
      <div className="flex items-center gap-2">
        <Button variant="primary" disabled={busy || !form.name.trim()} onClick={() => void save()}>{t(`${busy ? <LoaderCircle className="animate-spin" /> : null}保存场景包`)}</Button>
        <Button variant="ghost" onClick={() => edit(empty)}>{t(`清空`)}</Button>
      </div>
    </section>
  </div>;
}