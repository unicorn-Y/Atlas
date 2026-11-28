import { localizeTable, t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { FileText, LoaderCircle } from 'lucide-react';
import { api } from '../services/api';
import { Button } from '../ui/Button';
import { EditorDialog } from '../ui/EditorDialog';
import { PageState } from '../ui/PageState';

type Preview = { changes: Array<{ path: string; status: string; binary: boolean }>; removed_messages: number; legacy: boolean };
const changeLabels: Record<string, string> = localizeTable({ added: '删除新增文件', deleted: '恢复已删除文件', modified: '恢复修改文件' });

export default function ConversationRewindDialog({ apiBaseUrl, conversationId, messageId, onConfirm, onClose }: {
  apiBaseUrl: string;
  conversationId: string;
  messageId: string;
  onConfirm: () => Promise<boolean>;
  onClose: () => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [loadError, setLoadError] = useState('');
  const [submitError, setSubmitError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    void api<Preview>(apiBaseUrl, '/api/conversations/' + encodeURIComponent(conversationId) + '/rewind/preview', {
      method: 'POST', signal: controller.signal, json: { message_id: messageId },
    }).then((value) => {
      if (!controller.signal.aborted) setPreview(value);
    }).catch((cause) => {
      if (!controller.signal.aborted) setLoadError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => controller.abort();
  }, [apiBaseUrl, attempt, conversationId, messageId]);

  const confirm = async () => {
    if (!preview || busy) return;
    setSubmitError('');
    setBusy(true);
    try {
      if (await onConfirm()) onClose();
      else setSubmitError('撤回未完成。请确认原对话仍打开，且任务已经结束。');
    } catch (cause) {
      setSubmitError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(false); }
  };

  return <EditorDialog title={t("撤回对话和工作区文件")}
    description={t("查看预计受影响的消息和文件，再确认是否撤回。")}
    onClose={onClose} onSubmit={(event) => { event.preventDefault(); void confirm(); }}
    submitLabel={t("确认撤回")} busyLabel={t("正在撤回…")} submitVariant="danger" busy={busy} submitDisabled={!preview} error={submitError}>
    {!preview && !loadError && <PageState icon={LoaderCircle} title={t("正在检查工作区变化…")} tone="loading" />}
    {loadError && <PageState icon={FileText} title={t("无法读取撤回预览")} tone="error"
      action={<Button size="sm" onClick={() => { setLoadError(''); setAttempt((value) => value + 1); }}>{t(`重试`)}</Button>}>{loadError}</PageState>}
    {preview && <div className="grid min-w-0 gap-3">
      <p className="m-0 text-[13px] text-fg-2">{t("将撤回")} <strong className="tabular-nums text-heading">{preview.removed_messages}</strong> {t("条消息。")}</p>
      {preview.changes.length > 0 ? <ul className="m-0 min-w-0 list-none divide-y divide-line rounded-xl border border-line bg-card p-0" aria-label={t("受影响文件")}>
        {preview.changes.map((change) => <li key={change.path} className="grid min-w-0 gap-1 px-3 py-2.5">
          <span className="text-[12px] font-medium text-fg-2">{changeLabels[change.status] ?? t("恢复文件")}{change.binary ? t(" · 二进制文件") : ''}</span>
          <code className="text-[12px] text-fg [overflow-wrap:anywhere]">{change.path}</code>
        </li>)}
      </ul> : <p className="m-0 rounded-lg bg-sunken px-3 py-2.5 text-[12.5px] leading-relaxed text-fg-2">
        {preview.legacy ? t("这段旧对话没有可预览的文件检查点。确认后将使用原有撤销记录恢复文件。") : t("工作区文件没有变化。")}
      </p>}
    </div>}
  </EditorDialog>;
}
