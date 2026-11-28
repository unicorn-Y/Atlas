import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import { useAtlasStore } from '../../store/useAtlasStore';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { field, fieldArea, SectionTitle } from './shared';
import type { PersistentAgentRecord } from '../../services/persistentApi';

interface IdentityForm {
  description: string; model: string; reasoning: string; instructions: string;
  allow: string; deny: string; workspace: string;
}

/** 身份·模型：常驻指令 / 模型 / 推理 / 工具白名单黑名单 / 工作目录 / 启用。 */
export default function AgentIdentityTab({ agent }: { agent: PersistentAgentRecord }) {
  const models = useAtlasStore((state) => state.models);
  const updateAgent = useAtlasStore((state) => state.updateAgent);
  const [form, setForm] = useState<IdentityForm>(() => ({
    description: agent.description ?? '',
    model: agent.model ?? '',
    reasoning: agent.reasoning_effort ?? '',
    instructions: agent.instructions ?? '',
    allow: (agent.tools?.allow ?? []).join(', '),
    deny: (agent.tools?.deny ?? []).join(', '),
    workspace: agent.agent?.workspace ?? '',
  }));
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  useEffect(() => setNote(''), [agent.id]);
  const dirty = form.description !== (agent.description ?? '')
    || form.model !== (agent.model ?? '')
    || form.reasoning !== (agent.reasoning_effort ?? '')
    || form.instructions !== (agent.instructions ?? '')
    || form.workspace !== (agent.agent?.workspace ?? '')
    || form.allow !== (agent.tools?.allow ?? []).join(', ')
    || form.deny !== (agent.tools?.deny ?? []).join(', ');

  const patch = (value: Partial<IdentityForm>) => setForm((current) => Object.assign({}, current, value));

  const save = async () => {
    setBusy(true);
    const split = (value: string) => value.split(/[,，\s]+/).map((item) => item.trim()).filter(Boolean);
    const result = await updateAgent(agent.id, {
      description: form.description.trim(),
      model: form.model,
      reasoning_effort: form.reasoning,
      instructions: form.instructions,
      tools: { allow: split(form.allow), deny: split(form.deny) },
      agent: { workspace: form.workspace.trim() },
    });
    setBusy(false);
    setNote(result ? '已保存' : '没有保存成功');
  };

  return <div className="grid max-w-[640px] gap-5">
    <section className="grid gap-3" aria-label={t("身份与模型")}>
      <SectionTitle hint={t("名字不改，其他随时可改")}>{t(`身份与模型`)}</SectionTitle>
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("一句话职责")}
        <input value={form.description} onChange={(event) => patch({ description: event.target.value })} className={field} />
      </label>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("模型")}
          <select value={form.model} onChange={(event) => patch({ model: event.target.value })} className={field}>
            <option value="">{t(`跟随全局模型`)}</option>
            {models.map((model) => <option key={model.id} value={model.id}>{model.name || model.id}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("推理档位")}
          <select value={form.reasoning} onChange={(event) => patch({ reasoning: event.target.value })} className={field}>
            <option value="">{t(`默认`)}</option>
            {(['minimal', 'low', 'medium', 'high'] as const).map((effort) => <option key={effort} value={effort}>{effort}</option>)}
          </select>
        </label>
      </div>
    </section>

    <section className="grid gap-3" aria-label={t("常驻指令")}>
      <SectionTitle hint={t("这段文字会跟着它的每一次运行")}>{t(`常驻指令`)}</SectionTitle>
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("它的长期记忆和做事方式")}
        <textarea rows={7} value={form.instructions} onChange={(event) => patch({ instructions: event.target.value })}
          className={cn(fieldArea, 'resize-y')} />
      </label>
    </section>

    <section className="grid gap-3" aria-label={t("工具与工作目录")}>
      <SectionTitle hint={t("留空即不限制")}>{t(`工具与工作目录`)}</SectionTitle>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("只许用的工具（逗号分隔，留空不限制）")}
          <input value={form.allow} onChange={(event) => patch({ allow: event.target.value })} placeholder="read, write, browser" className={cn(field, 'font-mono text-[12px]')} />
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("禁用的工具")}
          <input value={form.deny} onChange={(event) => patch({ deny: event.target.value })} placeholder="terminal" className={cn(field, 'font-mono text-[12px]')} />
        </label>
      </div>
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("工作目录（留空跟随主工作区）")}
        <input value={form.workspace} onChange={(event) => patch({ workspace: event.target.value })} className={cn(field, 'font-mono text-[12px]')} />
      </label>
    </section>

    <div className="flex items-center gap-3 border-t border-line pt-4">
      <Button variant="secondary" disabled={!dirty || busy} onClick={() => void save()}>{busy ? t("保存中…") : t("保存")}</Button>
      <span role="status" className="min-w-0 text-[12.5px] text-fg-3">{note || (dirty ? t("有未保存的改动") : t("没有改动"))}</span>
    </div>
  </div>;
}