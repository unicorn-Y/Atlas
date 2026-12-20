import { relativeTime } from '../../services/api';
import { href, type Item } from './radarApi';
export function Original({
  url,
  label,
  onRead,
}: {
  url: string;
  label: string;
  onRead?: () => void;
}) {
  const safe = href(url);
  return safe ? (
    <a
      href={safe}
      target="_blank"
      rel="noopener noreferrer"
      referrerPolicy="no-referrer"
      onClick={onRead}
    >
      {label}
    </a>
  ) : (
    <span>{label}</span>
  );
}
type Props = {
  rows: Item[];
  focus: string;
  act: (r: Item, action: string) => void;
  busy: boolean;
};
export default function RadarTimelineView({ rows, focus, act, busy }: Props) {
  return (
    <section aria-label="聚合时间轴" className="radar-timeline">
      {!rows.length && <p className="radar-empty">当前筛选下暂无事件</p>}
      {rows.map((r) => (
        <article
          key={r.id}
          id={'radar-event-' + (r.cluster_id || r.id)}
          className={
            'radar-event' + (focus && focus === r.cluster_id ? ' radar-highlight' : '')
          }
        >
          <header className="radar-meta">
            <span className={'radar-priority radar-' + r.priority}>{r.priority}</span>
            <time dateTime={r.published_at}>
              {relativeTime(r.published_at) || '发布时间未知'}
            </time>
            <span className="radar-count">{r.source_count || 1} 源提及</span>
            <span>{r.category}</span>
          </header>
          <h3>
            <Original url={r.url} label={r.title} onRead={() => act(r, 'read')} />
          </h3>
          {r.summary && <p className="radar-event-summary">{r.summary}</p>}
          {!!r.score_reasons?.length && (
            <div className="radar-reasons">
              {r.score_reasons.map((v, i) => (
                <span key={i}>{v}</span>
              ))}
            </div>
          )}
          {r.mentions && r.mentions.length > 0 && (
            <details className="radar-mentions">
              <summary>各平台原文</summary>
              <ul>
                {r.mentions.map((m, i) => (
                  <li key={i}>
                    <Original url={m.url} label={m.platform + ' · ' + m.title} />
                  </li>
                ))}
              </ul>
            </details>
          )}
          <footer className="radar-actions">
            {href(r.url) && (
              <Original url={r.url} label="原文 ↗" onRead={() => act(r, 'read')} />
            )}
            <button
              aria-pressed={r.is_starred}
              disabled={busy}
              onClick={() => act(r, r.is_starred ? 'unstar' : 'star')}
            >
              {r.is_starred ? '取消星标' : '星标'}
            </button>
            <button
              data-saved={r.saved_to_cortex || undefined}
              disabled={busy || r.saved_to_cortex}
              onClick={() => act(r, 'save_to_cortex')}
            >
              {r.saved_to_cortex ? '已收入记忆' : '收入记忆'}
            </button>
            <button className="radar-dismiss" disabled={busy} onClick={() => act(r, 'dismiss')}>
              屏蔽
            </button>
          </footer>
        </article>
      ))}
    </section>
  );
}
