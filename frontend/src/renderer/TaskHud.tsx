import { localizeTable, t } from './services/i18n';
import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ArrowUpRight, MousePointer2, MousePointer2Off, Minus, X } from 'lucide-react';
import { Button } from './ui/Button';
import './desktop-surface';
import './task-hud.css';

type HudData = { state: 'running' | 'waiting' | 'idle'; summary: string; conversationId?: string };
const labels = localizeTable({ running: '运行中', waiting: '等待处理', idle: '空闲' });

function TaskHud() {
  const [data, setData] = useState<HudData>({ state: 'idle', summary: '' });
  const [through, setThrough] = useState(false);
  const desktop = window.atlasDesktop;
  useEffect(() => {
    const offData = desktop?.onTaskHudData?.(setData);
    const offClickThrough = desktop?.onTaskHudClickThroughState?.(setThrough);
    desktop?.readyTaskHud?.();
    return () => { offData?.(); offClickThrough?.(); };
  }, [desktop]);

  const throughLabel = through ? '恢复窗口交互' : '开启点击穿透';
  const returnLabel = data.conversationId ? '返回对应任务' : '返回 Atlas';

  return <main className="desktop-hud task-hud" aria-label={t("Atlas 任务浮窗")} data-status={data.state} onKeyDown={(event) => {
    if (event.key !== 'Escape') return;
    if (through) desktop?.setTaskHudClickThrough?.(false);
    else desktop?.hideTaskHud?.();
  }}>
    <div className="desktop-float">
      <span className="task-hud-signal" aria-hidden="true"><i /></span>
      <div className="desktop-hud-detail" role="status">
        <p className="desktop-hud-title">{t(`任务 · ${labels[data.state]}`)}</p>
        {through ? <p className="desktop-hud-caption task-hud-summary">{t(`点击穿透已开启。用 /hud 恢复交互。`)}</p> :
          data.summary && data.summary !== labels[data.state] && <p className="desktop-hud-caption task-hud-summary" title={data.summary}>{data.summary}</p>}
      </div>
      <div className="desktop-hud-actions">
        <Button size="icon" variant={through ? 'secondary' : 'ghost'} aria-pressed={through} title={throughLabel} aria-label={throughLabel} onClick={() => desktop?.setTaskHudClickThrough?.(!through)}>
          {through ? <MousePointer2Off aria-hidden="true" /> : <MousePointer2 aria-hidden="true" />}
        </Button>
        <Button size="icon" variant="secondary" title={returnLabel} aria-label={returnLabel} onClick={() => desktop?.taskHudReturn?.()}><ArrowUpRight aria-hidden="true" /></Button>
        <Button size="icon" variant="ghost" title={t("隐藏任务浮窗（Esc）")} aria-label={t("隐藏任务浮窗")} onClick={() => desktop?.hideTaskHud?.()}><Minus aria-hidden="true" /></Button>
        <Button size="icon" variant="ghost" title={t("关闭任务浮窗")} aria-label={t("关闭任务浮窗")} onClick={() => desktop?.closeTaskHud?.()}><X aria-hidden="true" /></Button>
      </div>
    </div>
  </main>;
}

createRoot(document.getElementById('root')!).render(<TaskHud />);
