import { relativeTime } from '../../services/api';
import { sourceNames, type Board } from './radarApi';
import { Original } from './RadarTimelineView';

type Props = { boards: Board[]; poll: (ids: string[]) => void; busy: boolean };

function PlatformCard({ board, poll, busy }: Omit<Props, 'boards'> & { board: Board }) {
  const last = board.sources
    .map((s) => s.last_success_at || '')
    .sort()
    .at(-1);
  return (
    <article className="radar-column">
      <header className="radar-column-head">
        <h3>{sourceNames[board.platform] || board.platform}</h3>
        <span className="radar-count">{board.count} 条</span>
        <button
          className="radar-ghost"
          disabled={busy}
          onClick={() => poll(board.sources.map((s) => s.id))}
        >
          刷新本列
        </button>
      </header>
      <div
        className="radar-column-scroll"
        tabIndex={0}
        aria-label={(sourceNames[board.platform] || board.platform) + ' 列表'}
      >
        <details className="radar-sources-info">
          <summary>
            {board.sources.length} 个源 · {relativeTime(last) || '尚未刷新'}
          </summary>
          <ul>
            {board.sources.map((s) => (
              <li key={s.id}>
                {s.name} · {s.count} 条 · {relativeTime(s.last_success_at) || '尚未刷新'}
              </li>
            ))}
          </ul>
        </details>
        <ol className="radar-ranked">
          {board.items.map((r, i) => (
            <li key={r.id}>
              <span aria-hidden="true" className="radar-rank">
                {String(i + 1).padStart(2, '0')}
              </span>
              <div>
                <Original url={r.url} label={r.title} />
                <div className="radar-board-meta">
                  <span className={'radar-priority radar-' + r.priority}>{r.priority}</span>
                  <time dateTime={r.published_at}>
                    {relativeTime(r.published_at) || '发布时间未知'}
                  </time>
                </div>
              </div>
            </li>
          ))}
        </ol>
      </div>
    </article>
  );
}
export default function RadarBoardView({ boards, poll, busy }: Props) {
  const active = boards.filter((b) => b.items.length > 0),
    empty = boards.filter((b) => !b.items.length);
  return (
    <section aria-label="分平台看板">
      <div className="radar-board">
        {active.map((board) => (
          <PlatformCard key={board.platform} {...{ board, poll, busy }} />
        ))}
      </div>
      {empty.length > 0 && (
        <details className="radar-empty-boards">
          <summary>暂无条目的平台（{empty.length}）</summary>
          <ul>
            {empty.map((b) => (
              <li key={b.platform}>
                <span>{sourceNames[b.platform] || b.platform}</span>
                <small>{b.sources.length} 个源 · 0 条</small>
                <button
                  className="radar-ghost"
                  disabled={busy}
                  onClick={() => poll(b.sources.map((s) => s.id))}
                >
                  刷新本列
                </button>
              </li>
            ))}
          </ul>
        </details>
      )}
      {!boards.length && <p className="radar-empty">暂无已启用的平台</p>}
    </section>
  );
}
