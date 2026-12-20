import { useState } from 'react';
import type { Brief } from './radarApi';
type Props = {
  brief: Brief | null;
  windowHours: string;
  setWindow: (h: string) => void;
  refresh: () => void;
  focus: (id: string) => void;
  busy: boolean;
};
export default function RadarBriefStrip({
  brief,
  windowHours,
  setWindow,
  refresh,
  focus,
  busy,
}: Props) {
  const [open, setOpen] = useState(true);
  return (
    <section className="radar-brief" aria-label="AI 异动态势简报">
      <header className="radar-brief-head">
        <h3>
          <button
            aria-expanded={open}
            aria-controls="radar-brief-content"
            className="radar-brief-toggle"
            onClick={() => setOpen((v) => !v)}
          >
            <span aria-hidden="true" className="radar-chevron" />
            <span>AI 异动态势简报</span>
          </button>
        </h3>
        {brief && <small>{brief.mode === 'llm' ? '模型摘要' : '规则摘要'}</small>}
        <div className="radar-brief-tools">
          <select
            aria-label="简报时间窗"
            value={windowHours}
            onChange={(e) => setWindow(e.target.value)}
          >
            <option value="2">近 2 小时</option>
            <option value="24">近 24 小时</option>
          </select>
          <button disabled={busy} onClick={refresh}>
            更新简报
          </button>
        </div>
      </header>
      {open && (
        <div className="radar-brief-content" id="radar-brief-content">
          {brief?.fallback_used && brief.points.length > 0 && (
            <small className="radar-fallback">
              近 {brief.window_hours} 小时暂无突发，已展示近 {brief.effective_window_hours}{' '}
              小时重点
            </small>
          )}
          {brief?.points.length ? (
            <ol>
              {brief.points.map((p, i) => (
                <li key={p.cluster_id + i}>
                  <span className="radar-number" aria-hidden="true">
                    {String(i + 1).padStart(2, '0')}
                  </span>
                  <button className="radar-brief-link" onClick={() => focus(p.cluster_id)}>
                    {p.text}
                  </button>
                </li>
              ))}
            </ol>
          ) : (
            <p>{brief ? '近 24 小时暂无事件' : '正在读取简报'}</p>
          )}
        </div>
      )}
    </section>
  );
}
