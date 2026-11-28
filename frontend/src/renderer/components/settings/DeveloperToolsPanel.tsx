import { t } from '../../services/i18n';
/**
 * 开发者工具开关（DSH B-F03-SETTINGS-09 的 Atlas 对应节）。
 *
 * 偏好持久化在 localStorage，并通过 `atlas:developer-tools-changed` 广播；
 * 关闭时本节的取证动作整组隐藏，开启后才出现。动作全部复用现有桌面桥：
 * 实时调试浮层、DevTools、堆快照与性能追踪，不新增第二套诊断通道。
 */
import { useEffect, useState } from 'react';
import { Bug, Code2, Gauge, Layers, Play, Square, TerminalSquare } from 'lucide-react';
import { Switch } from '../primitives/Switch';
import { usePanelAlive } from './panelLifecycle';

export const DEVELOPER_TOOLS_PREF = 'atlas.preference.developer-tools';

/** @returns 本机是否已开启开发者工具。 */
export function readDeveloperTools(): boolean {
  try { return localStorage.getItem(DEVELOPER_TOOLS_PREF) === 'true'; } catch { return false; }
}

/** 写入偏好并广播；存储不可用时仍更新本次会话。 */
export function writeDeveloperTools(enabled: boolean): void {
  try { localStorage.setItem(DEVELOPER_TOOLS_PREF, String(enabled)); } catch { /* local preference only */ }
  window.dispatchEvent(new Event('atlas:developer-tools-changed'));
}

const row = 'flex flex-wrap items-center justify-between gap-3 border-b border-line py-2.5';
const action = 'pressable h-8 rounded-lg bg-sunken px-2.5 text-[11.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-45';

export default function DeveloperToolsPanel() {
  const alive = usePanelAlive();
  const [enabled, setEnabled] = useState(readDeveloperTools);
  const [message, setMessage] = useState('');
  const [traceActive, setTraceActive] = useState(false);
  // 浏览器模式没有桌面桥；动作按钮只在这种情况下禁用，开关本身仍可保存。
  const bridge = typeof window === 'undefined' ? undefined : window.atlasDesktop;

  useEffect(() => {
    const sync = () => setEnabled(readDeveloperTools());
    window.addEventListener('atlas:developer-tools-changed', sync);
    return () => window.removeEventListener('atlas:developer-tools-changed', sync);
  }, []);

  const change = (next: boolean) => {
    setEnabled(next);
    writeDeveloperTools(next);
    setMessage(next ? t("开发者工具已开启") : t("开发者工具已关闭，取证动作已隐藏"));
  };

  const openDevTools = async () => {
    if (!bridge?.openDevTools) { setMessage(t("当前环境不能打开 DevTools")); return; }
    try {
      const opened = await bridge.openDevTools();
      if (alive.current) setMessage(opened ? t("已打开开发者工具") : t("没有可打开 DevTools 的窗口"));
    }
    catch (error) { if (alive.current) setMessage(t(`打开 DevTools 失败：${error instanceof Error ? error.message : String(error)}`)); }
  };

  const snapshot = async () => {
    if (!bridge?.captureHeapSnapshot) { setMessage(t("当前环境不能采集堆快照")); return; }
    try {
      const saved = await bridge.captureHeapSnapshot();
      if (alive.current) setMessage(saved ? t(`Heap Snapshot 已保存：${saved}`) : t("已取消导出"));
    } catch (error) { if (alive.current) setMessage(t(`采集堆快照失败：${error instanceof Error ? error.message : String(error)}`)); }
  };

  const toggleTrace = async () => {
    try {
      if (!traceActive) {
        if (!bridge?.startPerformanceTrace) { setMessage(t("当前环境不能开始性能追踪")); return; }
        await bridge.startPerformanceTrace();
        if (!alive.current) return;
        setTraceActive(true);
        setMessage(t("性能追踪已开始；复现问题后停止并导出"));
      } else {
        const saved = await bridge?.stopPerformanceTrace?.();
        if (!alive.current) return;
        setTraceActive(false);
        setMessage(saved ? t(`性能追踪已保存：${saved}`) : t("性能追踪已停止，未保存文件"));
      }
    } catch (error) { if (alive.current) setMessage(t(`性能追踪操作失败：${error instanceof Error ? error.message : String(error)}`)); }
  };

  const toggleDebugOverlay = () => {
    window.dispatchEvent(new CustomEvent('atlas:toggle-debug-overlay'));
    setMessage(t("已切换实时调试浮层"));
  };

  return <section aria-label={t("开发者工具")} data-developer-tools={enabled ? 'on' : 'off'}>
    <div className={row}>
      <div className="min-w-0">
        <div id="developer-tools-label" className="text-[13px] font-medium text-fg">{t(`开发者工具`)}</div>
        <p className="m-0 mt-0.5 max-w-[520px] text-[11.5px] leading-relaxed text-fg-3">
          {t("开启后显示实时调试浮层、DevTools、堆快照与性能追踪入口；关闭即隐藏。偏好只保存在本机。")}
        </p>
      </div>
      <Switch id="developer-tools" checked={enabled} onChange={change} label={t("启用开发者工具")} description={t("本机偏好；不影响普通用户界面")} />
    </div>

    {enabled && <>
      <div className="mt-2 grid gap-1.5" aria-label={t("开发者取证动作")}>
        <button type="button" className={action} onClick={toggleDebugOverlay}><Bug size={13} aria-hidden="true" className="mr-1.5 inline" />{t("切换实时调试浮层")}</button>
        <button type="button" className={action} disabled={!bridge?.openDevTools} onClick={() => void openDevTools()}><Code2 size={13} aria-hidden="true" className="mr-1.5 inline" />{t("打开 DevTools")}</button>
        <button type="button" className={action} disabled={!bridge?.captureHeapSnapshot} onClick={() => void snapshot()}><Layers size={13} aria-hidden="true" className="mr-1.5 inline" />{t("采集堆快照")}</button>
        <button type="button" className={action} disabled={!bridge?.startPerformanceTrace} onClick={() => void toggleTrace()}>
          {traceActive ? <Square size={12} aria-hidden="true" className="mr-1.5 inline" /> : <Play size={12} aria-hidden="true" className="mr-1.5 inline" />}
          {traceActive ? t("停止并导出性能追踪") : t("开始性能追踪")}
        </button>
      </div>
      <p className="m-0 mt-2 flex items-start gap-1.5 text-[11px] leading-relaxed text-fg-3">
        <TerminalSquare size={12} aria-hidden="true" className="mt-0.5 shrink-0" />
        {t("DevTools 会附加到当前窗口；性能追踪与堆快照写入本机数据目录，不会上传。命令行 /debug 与 Ctrl+Shift+D 仍可直接切换调试浮层。")}
      </p>
    </>}

    {message && <p role="status" className="m-0 mt-2 text-[11.5px] text-fg-2 [overflow-wrap:anywhere]">{message}</p>}
    {!enabled && <p className="m-0 mt-2 flex items-start gap-1.5 text-[11px] text-fg-3"><Gauge size={12} aria-hidden="true" className="mt-0.5 shrink-0" />{t("常规诊断仍在「诊断」里，不需要开发者工具。")}</p>}
  </section>;
}