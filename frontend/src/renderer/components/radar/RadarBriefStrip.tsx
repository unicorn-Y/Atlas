import type {Brief} from './radarApi';
export default function RadarBriefStrip({brief,windowHours,setWindow,refresh,focus,busy}:{brief:Brief|null;windowHours:string;setWindow:(h:string)=>void;refresh:()=>void;focus:(id:string)=>void;busy:boolean}){
  return <details className="radar-brief" open><summary>AI 异动态势简报</summary>
    <div className="radar-row"><select aria-label="简报时间窗" value={windowHours} onChange={e=>setWindow(e.target.value)}><option value="2">近 2 小时</option><option value="24">近 24 小时</option></select>
    <button disabled={busy} onClick={refresh}>更新简报</button>{brief&&<small>{brief.mode==='llm'?'模型摘要':'规则摘要'}</small>}</div>
    {brief?.points.length?<ol>{brief.points.map((p,i)=><li key={p.cluster_id+i}><button className="radar-text" onClick={()=>focus(p.cluster_id)}>{p.text}</button></li>)}</ol>:<small>当前时段暂无重点异动</small>}
  </details>;
}
