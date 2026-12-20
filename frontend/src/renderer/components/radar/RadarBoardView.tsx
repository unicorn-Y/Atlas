import { relativeTime } from '../../services/api';
import { sourceNames,type Board } from './radarApi';
import { Original } from './RadarTimelineView';
export default function RadarBoardView({boards,poll,busy}:{boards:Board[];poll:(ids:string[])=>void;busy:boolean}){return <section className="radar-board" aria-label="分平台看板">{boards.map(b=><article key={b.platform}>
  <header className="radar-row"><h3>{sourceNames[b.platform]||b.platform}</h3><small>{b.count} 条</small><button disabled={busy} onClick={()=>poll(b.sources.map(s=>s.id))}>刷新本列</button></header>
  <details><summary>{b.sources.length} 个源 · {relativeTime(b.sources.map(s=>s.last_success_at||'').sort().at(-1))||'尚未刷新'}</summary>{b.sources.map(s=><div key={s.id}><small>{s.name} · {s.count} 条 · {relativeTime(s.last_success_at)||'尚未刷新'}</small></div>)}</details>
  <ol>{b.items.map(r=><li key={r.id}><small>{r.priority} · {relativeTime(r.published_at)}</small><Original url={r.url} label={r.title}/></li>)}</ol>
  </article>)}</section>;}
