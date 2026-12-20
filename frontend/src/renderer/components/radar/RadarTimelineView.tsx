import { relativeTime } from '../../services/api';
import { href,type Item } from './radarApi';
export function Original({url,label,onRead}:{url:string;label:string;onRead?:()=>void}){const safe=href(url);return safe?<a href={safe} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer" onClick={onRead}>{label}</a>:null;}
export default function RadarTimelineView({rows,focus,act,busy}:{rows:Item[];focus:string;act:(r:Item,action:string)=>void;busy:boolean}){return <section aria-label="聚合时间轴" className="radar-timeline">
  {!rows.length&&<p>当前筛选下暂无事件</p>}
  {rows.map(r=><article key={r.id} id={'radar-event-'+(r.cluster_id||r.id)} className={focus&&focus===r.cluster_id?'radar-highlight':''}>
    <div className="radar-row"><strong className={'radar-priority radar-'+r.priority}>{r.priority}</strong><small>{relativeTime(r.published_at||r.fetched_at)}</small><small>{r.source_count||1} 源提及</small><small>{r.category}</small></div>
    <h3>{r.title}</h3>{r.summary&&<p>{r.summary}</p>}
    <div className="radar-reasons">{r.score_reasons?.map((v,i)=><small key={i}>{v}</small>)}</div>
    {r.mentions&&r.mentions.length>0&&<details><summary>各平台原文</summary>{r.mentions.map((m,i)=><div key={i}><Original url={m.url} label={m.platform+' · '+m.title}/></div>)}</details>}
    <footer className="radar-row"><Original url={r.url} label="原文" onRead={()=>act(r,'read')}/><button disabled={busy} onClick={()=>act(r,r.is_starred?'unstar':'star')}>{r.is_starred?'取消星标':'星标'}</button><button disabled={busy||r.saved_to_cortex} onClick={()=>act(r,'save_to_cortex')}>{r.saved_to_cortex?'已收入记忆':'收入记忆'}</button><button disabled={busy} onClick={()=>act(r,'dismiss')}>屏蔽</button></footer>
  </article>)}</section>;}
