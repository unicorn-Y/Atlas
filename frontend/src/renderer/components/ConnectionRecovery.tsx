import { t } from '../services/i18n';
import { RotateCcw } from 'lucide-react';

export async function recoverBackendConnection(options: {
  retry: () => void | Promise<void>;
  restart?: () => void | Promise<void>;
  confirmRestart: () => boolean;
}): Promise<void> {
  if (!options.restart) {
    await options.retry();
    return;
  }
  if (options.confirmRestart()) await options.restart();
}

export function ConnectionRecovery({ onRetry, onRestart }: {
  onRetry: () => void | Promise<void>;
  onRestart?: () => void | Promise<void>;
}) {
  return <div role="status" className="inline-flex items-center gap-2 rounded-lg bg-danger-soft/70 py-0.5 pr-0.5 pl-2 text-[12px] text-danger">
    <i aria-hidden className="size-1.5 shrink-0 rounded-full bg-danger" />
    <span className="shrink-0 whitespace-nowrap">{t(`后端没有连接`)}</span>
    <button type="button" className="pressable inline-flex h-7 shrink-0 items-center gap-1 whitespace-nowrap rounded-md bg-surface px-2 text-[11.5px] font-medium text-danger ring-1 ring-danger/25 hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"
      onClick={() => void recoverBackendConnection({
        retry: onRetry,
        restart: onRestart,
        confirmRestart: () => window.confirm(t('重启 Atlas 后端以恢复连接？当前正在运行的任务可能会中断。')),
      })}>
      <RotateCcw size={12} className="shrink-0" aria-hidden />
      {onRestart ? t("重启后端") : t("重试连接")}
    </button>
  </div>;
}
