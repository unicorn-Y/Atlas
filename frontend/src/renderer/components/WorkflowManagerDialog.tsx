import { t } from '../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { api } from '../services/api';
import { useAtlasStore } from '../store/useAtlasStore';
import { Button } from '../ui/Button';
import { Dialog } from '../ui/Dialog';
import WorkflowRunPanel from './WorkflowRunPanel';

type Step = { id: string; title: string; goal: string; depends_on: string[]; acceptance: string[] };
type Template = { id: string; name: string; goal: string; steps: Step[]; builtin?: boolean };
type Node = { id: string; title?: string; goal: string; status: string; output?: string | null; error?: string | null; metadata?: Record<string, unknown> };
type Run = { workflow_id: string; status: string; created_at: string; updated_at: string; graph: { goal: string; nodes: Node[]; args?: Record<string, unknown> }; events: Array<{ sequence?: number; timestamp?: string; type?: string; node_id?: string; message?: string; payload?: Record<string, unknown> }> };
type SavedDefinition = { name: string; description: string; whenToUse?: string; scope: string; path: string; args?: Record<string, { type: string; required?: boolean; default?: unknown }> };

const emptyBlueprint = (): Template => ({ id: '', name: '', goal: '', steps: [{ id: 'step-1', title: '', goal: '', depends_on: [], acceptance: [''] }] });
const clone = (template: Template): Template => structuredClone(template);

export default function WorkflowManagerDialog({ apiBaseUrl, open, onClose, onRun, onToast }: {
  apiBaseUrl: string; open: boolean; onClose: () => void; onRun: (goal: string) => void; onToast: (text: string) => void;
}) {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [runs, setRuns] = useState<Run[]>([]);
  const [selected, setSelected] = useState('');
  const [draft, setDraft] = useState<Template>(emptyBlueprint);
  const [selectedRun, setSelectedRun] = useState('');
  const [savedDefinitions, setSavedDefinitions] = useState<SavedDefinition[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [saveName, setSaveName] = useState('');
  const [saveDescription, setSaveDescription] = useState('');
  const [saveScope, setSaveScope] = useState<'project' | 'global'>('project');
  const [savingDefinition, setSavingDefinition] = useState(false);
  const workspacePath = useAtlasStore((state) => {
    const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
    return conversation?.worktree_path || conversation?.workspace || '';
  });
  const refresh = useCallback(async () => {
    try {
      const [saved, recent, definitions] = await Promise.all([
        api<{ templates: Template[] }>(apiBaseUrl, '/api/workflows/templates'),
        api<{ runs: Run[] }>(apiBaseUrl, '/api/workflows/runs?limit=100'),
        workspacePath
          ? api<{ workflows: SavedDefinition[] }>(apiBaseUrl, `/api/workflows/saved?workspace_path=${encodeURIComponent(workspacePath)}`)
          : Promise.resolve({ workflows: [] }),
      ]);
      setTemplates(saved.templates); setRuns(recent.runs); setSavedDefinitions(definitions.workflows); setError('');
      const current = saved.templates.find((item) => item.id === selected) ?? saved.templates[0];
      if (current) { setSelected(current.id); setDraft(clone(current)); }
      if (!selected && !current) { setSelected(''); setDraft(emptyBlueprint()); }
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  }, [apiBaseUrl, selected, workspacePath]);
  useEffect(() => { if (open) void refresh(); }, [open, apiBaseUrl, workspacePath]);
  useEffect(() => {
    const run = runs.find((item) => item.workflow_id === selectedRun);
    if (!run) return;
    setSaveName((current) => current || run.graph?.goal?.slice(0, 64) || run.workflow_id.slice(0, 12));
  }, [runs, selectedRun]);
  const saveRunDefinition = async () => {
    if (!selectedRun || !saveName.trim() || !saveDescription.trim()) return;
    setSavingDefinition(true); setError('');
    try {
      await api(apiBaseUrl, `/api/workflows/runs/${encodeURIComponent(selectedRun)}/save`, {
        method: 'POST', json: {
          workspace_path: workspacePath,
          name: saveName.trim(), description: saveDescription.trim(), scope: saveScope,
        },
      });
      onToast(t('已保存为 .dwf.ts 工作流'));
      setSaveDescription('');
      await refresh();
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setSavingDefinition(false); }
  };
  const deleteDefinition = async (definition: SavedDefinition) => {
    if (!workspacePath) return;
    try {
      await api(apiBaseUrl, `/api/workflows/saved/${encodeURIComponent(definition.name)}?workspace_path=${encodeURIComponent(workspacePath)}&scope=${definition.scope}`, { method: 'DELETE' });
      onToast(t('已删除保存的工作流'));
      await refresh();
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const runSavedDefinition = (definition: SavedDefinition) => {
    onRun(`请在工作流中运行已保存定义「${definition.name}」（scope=${definition.scope}）。优先调用 CreateWorkflow 的 saved 来源：{"name":"${definition.name}","scope":"${definition.scope}"}；若需要参数，先向用户询问，不要凭空填写。`);
    onClose();
  };
  const selectTemplate = (template: Template) => { setSelected(template.id); setDraft(clone(template)); };
  const updateStep = (index: number, patch: Partial<Step>) => setDraft((current) => ({ ...current, steps: current.steps.map((step, at) => at === index ? { ...step, ...patch } : step) }));
  const moveStep = (index: number, delta: number) => setDraft((current) => {
    const next = [...current.steps]; const target = index + delta;
    if (target < 0 || target >= next.length) return current;
    [next[index], next[target]] = [next[target], next[index]];
    return { ...current, steps: next };
  });
  const save = async () => {
    setBusy(true); setError('');
    const payload = { name: draft.name, goal: draft.goal, steps: draft.steps.map((step) => ({ ...step,
      depends_on: step.depends_on.filter(Boolean), acceptance: step.acceptance.map((item) => item.trim()).filter(Boolean) })) };
    try {
      const result = draft.id && !draft.id.startsWith('builtin-')
        ? await api<{ template: Template }>(apiBaseUrl, `/api/workflows/templates/${encodeURIComponent(draft.id)}`, { method: 'PUT', json: payload })
        : await api<{ template: Template }>(apiBaseUrl, '/api/workflows/templates', { method: 'POST', json: payload });
      await refresh(); selectTemplate(result.template); onToast(t("Blueprint 已保存"));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const remove = async () => {
    if (!draft.id || draft.id.startsWith('builtin-')) return;
    try { await api(apiBaseUrl, `/api/workflows/templates/${encodeURIComponent(draft.id)}`, { method: 'DELETE' }); setSelected(''); setDraft(emptyBlueprint()); await refresh(); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const run = () => {
    const plan = draft.steps.map((step, index) => ({ order: index + 1, id: step.id, title: step.title, goal: step.goal, depends_on: step.depends_on, acceptance: step.acceptance }));
    onRun(`按以下 Blueprint 创建可编辑的有序工作流 DAG。执行前保留步骤顺序、依赖和验收项；如果拆解需要调整，先在计划中提出编辑结果再执行。\n\n目标：${draft.goal}\n模板：${draft.name}\n步骤计划（JSON）：\n${JSON.stringify(plan, null, 2)}`);
    onClose();
  };
  return <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }} label={t("动态工作流")} className="flex max-h-[min(820px,calc(100vh-32px))] w-[min(1100px,calc(100vw-32px))] flex-col bg-panel p-5">
    <header className="mb-4 flex items-center gap-3"><div className="min-w-0 flex-1"><h2 className="m-0 text-[17px] font-semibold text-heading">{t(`Blueprint 工作流`)}</h2><p className="m-0 mt-1 text-[12.5px] text-fg-3">{t(`选择内置蓝图或保存自己的步骤方案；顺序、依赖与验收项在运行前可编辑。`)}</p></div><Button variant="ghost" onClick={() => { setSelected(''); setDraft(emptyBlueprint()); }}>{t(`新建 Blueprint`)}</Button><Button variant="ghost" onClick={() => void refresh()}>{t(`刷新`)}</Button></header>
    {error && <p role="alert" className="m-0 mb-3 rounded-lg bg-danger-soft p-2.5 text-[12px] text-danger">{error}</p>}
    <div className="grid min-h-0 flex-1 grid-cols-[minmax(180px,0.65fr)_minmax(0,1.5fr)] gap-4 overflow-hidden">
      <div className="min-h-0 overflow-auto rounded-xl bg-sunken p-3">
        <h3 className="m-0 mb-2 text-[12px] font-semibold text-fg-2">{t(`蓝图模板`)}</h3>
        <div className="grid gap-1">{templates.map((template) => <button key={template.id} onClick={() => selectTemplate(template)} className={`rounded-lg p-2.5 text-left ${selected === template.id ? 'bg-selected' : 'bg-panel hover:bg-hover'}`}>
          <b className="block truncate text-[12.5px] text-fg">{template.name}</b><span className="mt-1 block text-[10.5px] text-fg-3">{t(`${template.builtin ? '内置' : '我的模板'} · ${template.steps?.length ?? 1} 步`)}</span>
        </button>)}</div>
        <h3 className="mt-5 mb-2 text-[12px] font-semibold text-fg-2">{t(`最近运行`)}</h3>
        <div className="grid gap-1">{runs.map((item) => <button key={item.workflow_id} onClick={() => setSelectedRun(item.workflow_id)} className={`rounded-md px-2 py-1 text-left text-[11px] ${selectedRun === item.workflow_id ? 'bg-brand text-white' : 'bg-panel text-fg-2'}`}>{item.status} · {item.workflow_id.slice(0, 8)}</button>)}{!runs.length && <p className="text-[11px] text-fg-3">{t(`还没有已记录的运行。`)}</p>}</div>
        <h3 className="mt-5 mb-2 text-[12px] font-semibold text-fg-2">{t(`已保存工作流`)} <span className="font-normal text-fg-3">(.dwf.ts)</span></h3>
        <div data-testid="workflow-saved-list" className="grid gap-1">
          {savedDefinitions.map((definition) => <div key={`${definition.scope}:${definition.name}`} className="rounded-md bg-panel px-2 py-1.5">
            <div className="flex items-center gap-1.5">
              <b className="min-w-0 flex-1 truncate text-[11px] text-fg">{definition.name}</b>
              <span className="rounded-full bg-sunken px-1.5 text-[9.5px] text-fg-3">{definition.scope === 'global' ? t('全局') : t('项目')}</span>
            </div>
            <p className="m-0 mt-0.5 line-clamp-2 text-[10px] text-fg-3">{definition.description}</p>
            <div className="mt-1 flex gap-1">
              <button type="button" className="rounded px-1.5 py-0.5 text-[10px] text-brand hover:bg-hover" onClick={() => runSavedDefinition(definition)}>{t('运行')}</button>
              <button type="button" className="rounded px-1.5 py-0.5 text-[10px] text-danger hover:bg-hover" onClick={() => void deleteDefinition(definition)}>{t('删除')}</button>
            </div>
          </div>)}
          {!savedDefinitions.length && <p className="text-[11px] text-fg-3">{t(`还没有保存的 .dwf.ts 工作流。`)}</p>}
        </div>
      </div>
      <div className="min-h-0 overflow-auto rounded-xl bg-sunken p-3">
        <div className="grid gap-2"><label className="grid gap-1 text-[11px] text-fg-3">{t("模板名称")}<input aria-label={t("Blueprint 名称")} value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} className="h-8 rounded-lg bg-panel px-2.5 text-[12px] text-fg" /></label>
          <label className="grid gap-1 text-[11px] text-fg-3">{t("工作流目标")}<textarea aria-label={t("Blueprint 目标")} value={draft.goal} onChange={(event) => setDraft({ ...draft, goal: event.target.value })} rows={2} className="resize-y rounded-lg bg-panel p-2.5 text-[12px] text-fg" /></label></div>
        <div className="mt-3 grid gap-2">{draft.steps.map((step, index) => <article key={`${step.id}-${index}`} className="rounded-lg bg-panel p-3">
          <header className="mb-2 flex items-center gap-2"><b className="flex-1 text-[12px] text-fg">{t(`第 ${index + 1} 步 · ${step.id}`)}</b><button type="button" aria-label={t("步骤上移")} disabled={index === 0} onClick={() => moveStep(index, -1)} className="text-[11px] text-brand disabled:opacity-30">{t(`上移`)}</button><button type="button" aria-label={t("步骤下移")} disabled={index === draft.steps.length - 1} onClick={() => moveStep(index, 1)} className="text-[11px] text-brand disabled:opacity-30">{t(`下移`)}</button><button type="button" aria-label={t("删除步骤")} disabled={draft.steps.length <= 1} onClick={() => setDraft({ ...draft, steps: draft.steps.filter((_, at) => at !== index) })} className="text-[11px] text-danger disabled:opacity-30">{t(`删除`)}</button></header>
          <div className="grid gap-2"><input aria-label={t(`步骤 ${index + 1} 标题`)} value={step.title} onChange={(event) => updateStep(index, { title: event.target.value })} placeholder={t("步骤标题")} className="h-8 rounded-lg bg-sunken px-2.5 text-[12px] text-fg" />
            <textarea aria-label={t(`步骤 ${index + 1} 目标`)} value={step.goal} onChange={(event) => updateStep(index, { goal: event.target.value })} placeholder={t("这一步要完成什么")} rows={2} className="resize-y rounded-lg bg-sunken p-2.5 text-[12px] text-fg" />
            <label className="grid gap-1 text-[10.5px] text-fg-3">{t("依赖步骤（ID，以逗号分隔）")}<input aria-label={t(`步骤 ${index + 1} 依赖`)} value={step.depends_on.join(', ')} onChange={(event) => updateStep(index, { depends_on: event.target.value.split(',').map((item) => item.trim()).filter(Boolean) })} placeholder={t("例如：inspect")} className="h-7 rounded-md bg-sunken px-2 text-[11px] text-fg" /></label>
            <label className="grid gap-1 text-[10.5px] text-fg-3">{t("验收项（每行一项）")}<textarea aria-label={t(`步骤 ${index + 1} 验收项`)} value={step.acceptance.join('\n')} onChange={(event) => updateStep(index, { acceptance: event.target.value.split('\n') })} rows={2} className="resize-y rounded-lg bg-sunken p-2 text-[11px] text-fg" /></label></div>
        </article>)}
          <Button variant="ghost" onClick={() => { let suffix = draft.steps.length + 1; while (draft.steps.some((step) => step.id === `step-${suffix}`)) suffix += 1; const id = `step-${suffix}`; setDraft({ ...draft, steps: [...draft.steps, { id, title: '', goal: '', depends_on: draft.steps.length ? [draft.steps[draft.steps.length - 1].id] : [], acceptance: [''] }] }); }}>{t(`添加步骤`)}</Button>
        </div>
        <div className="sticky bottom-0 mt-3 flex flex-wrap justify-end gap-2 border-t border-line bg-sunken py-3"><Button variant="ghost" disabled={!draft.id || draft.id.startsWith('builtin-')} onClick={() => void remove()}>{t(`删除模板`)}</Button><Button variant="ghost" disabled={busy || !draft.name || !draft.goal} onClick={() => void save()}>{busy ? t("保存中…") : draft.id?.startsWith('builtin-') ? t("另存为我的模板") : t("保存模板变更")}</Button><Button variant="primary" disabled={!draft.name || !draft.goal || draft.steps.some((step) => !step.title || !step.goal || !step.acceptance.some((item) => item.trim()))} onClick={run}>{t(`按此方案创建工作流`)}</Button></div>
        {selectedRun && <div className="mt-3 grid gap-2 rounded-lg bg-panel p-3">
          <WorkflowRunPanel apiBaseUrl={apiBaseUrl} workflowId={selectedRun} onToast={onToast} />
          <div data-testid="workflow-save-run" className="grid gap-1.5 border-t border-line pt-2">
            <p className="m-0 text-[11px] font-semibold text-fg-2">{t('把这个运行保存为命名工作流')}</p>
            <div className="flex flex-wrap gap-1.5">
              <input aria-label={t('保存名称')} value={saveName} onChange={(event) => setSaveName(event.target.value)} placeholder={t('名称（字母、数字、-_.）')} className="h-7 min-w-[8rem] flex-1 rounded-md bg-sunken px-2 text-[11px] text-fg" />
              <select aria-label={t('保存范围')} value={saveScope} onChange={(event) => setSaveScope(event.currentTarget.value as 'project' | 'global')} className="h-7 rounded-md bg-sunken px-1.5 text-[11px] text-fg">
                <option value="project">{t('项目')}</option><option value="global">{t('全局')}</option>
              </select>
              <button type="button" disabled={savingDefinition || !saveName.trim() || !saveDescription.trim()} onClick={() => void saveRunDefinition()} className="rounded-md bg-brand px-2 py-1 text-[10.5px] text-on-primary disabled:opacity-45">{savingDefinition ? t('保存中…') : t('保存 .dwf.ts')}</button>
            </div>
            <textarea aria-label={t('保存描述')} value={saveDescription} onChange={(event) => setSaveDescription(event.target.value)} rows={2} placeholder={t('这个工作流做什么，何时使用')} className="resize-y rounded-md bg-sunken px-2 py-1 text-[11px] text-fg" />
          </div>
        </div>}
      </div>
    </div>
  </Dialog>;
}
