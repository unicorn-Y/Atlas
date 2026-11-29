/** 计划任务编辑器的“是否有实际改动”判定。 */
import { triggerFromDraft } from './editor-timing.ts';
import type { TaskEditorDraft } from './TaskEditorFields.tsx';

/**
 * 保存语义下的草稿快照：名称与指令按保存时的 trim 比较，时间规则用最终
 * trigger 比较。这样只打开编辑器、重新格式化时间或输入多余空格都不会
 * 触发“未保存”提示，只有真正会改变保存结果时才提示。
 */
export function draftSignature(draft: TaskEditorDraft): string {
  return JSON.stringify({
    name: draft.name.trim(),
    prompt: draft.prompt.trim(),
    conversationId: draft.conversationId.trim(),
    trigger: triggerFromDraft(draft),
  });
}

export function sameDraft(left: TaskEditorDraft | null, right: TaskEditorDraft | null): boolean {
  if (left === null || right === null) return left === right;
  return draftSignature(left) === draftSignature(right);
}
