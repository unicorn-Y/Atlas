import { useCallback, useEffect, useRef, useState } from 'react';
import RadarBoardView from '../components/radar/RadarBoardView';
import RadarBriefStrip from '../components/radar/RadarBriefStrip';
import RadarTimelineView from '../components/radar/RadarTimelineView';
import RadarConfigDrawer from '../components/radar/RadarConfigDrawer';
import {
  call,
  eid,
  type Board,
  type Brief,
  type Filters,
  type Health,
  type Item,
  type Source,
} from '../components/radar/radarApi';
import '../components/radar/radar.css';

export default function RadarPage({
  apiBaseUrl: base,
  connected = true,
}: {
  apiBaseUrl: string;
  connected?: boolean;
}) {
  const [mode, setMode] = useState('feed'),
    [priority, setPriority] = useState('all'),
    [category, setCategory] = useState(''),
    [hours, setHours] = useState('24'),
    [search, setSearch] = useState(''),
    [q, setQ] = useState('');
  const [briefHours, setBriefHours] = useState('24'),
    [offset, setOffset] = useState(0),
    [focus, setFocus] = useState(''),
    [drawer, setDrawer] = useState(false);
  const [rows, setRows] = useState<Item[]>([]),
    [boards, setBoards] = useState<Board[]>([]),
    [sources, setSources] = useState<Source[]>([]),
    [health, setHealth] = useState<Health>({ errors: [] }),
    [brief, setBrief] = useState<Brief | null>(null);
  const [pinned, setPinned] = useState<Item | null>(null);
  const [error, setError] = useState(''),
    [receipt, setReceipt] = useState(''),
    [busy, setBusy] = useState(false),
    [nonce, reload] = useState(0);
  const locked = useRef(false),
    pageSize = 40;
  const focusRequest = useRef(0);
  useEffect(() => {
    const t = setTimeout(() => setQ(search.trim()), 200);
    return () => clearTimeout(t);
  }, [search]);
  useEffect(() => {
    setOffset(0);
  }, [priority, category, hours, q]);
  useEffect(() => {
    if (!connected) return;
    let live = true;
    const params: Filters = {
      priority: priority === 'star' ? 'all' : priority,
      starred_only: String(priority === 'star'),
      category,
      hours,
      q,
    };
    const qs = new URLSearchParams(params).toString();
    async function load() {
      try {
        const path =
          mode === 'feed'
            ? '/feed?mode=clusters&limit=' + pageSize + '&offset=' + offset + '&' + qs
            : '/boards?' + qs;
        const [list, src, h, b] = await Promise.all([
          call<{ items?: Item[]; boards?: Board[] }>(base, path),
          call<{ sources: Source[] }>(base, '/sources'),
          call<Health>(base, '/health'),
          call<Brief>(base, '/brief?window_hours=' + briefHours),
        ]);
        if (live) {
          setRows(list.items || []);
          setBoards(list.boards || []);
          setSources(src.sources);
          setHealth(h);
          setBrief(b);
          setError('');
        }
      } catch {
        if (live) setError('情报读取失败');
      }
    }
    void load();
    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden') void load();
    }, 60000);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [base, connected, mode, priority, category, hours, q, offset, briefHours, nonce]);
  useEffect(() => {
    if (focus && mode === 'feed')
      document.getElementById('radar-event-' + focus)?.scrollIntoView?.({ block: 'center' });
  }, [focus, pinned, rows, mode]);
  const run = useCallback(async (op: () => Promise<unknown>) => {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setReceipt('');
    try {
      await op();
      reload((n) => n + 1);
    } catch {
      setError('操作未完成，请检查配置后重试');
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }, []);
  const poll = (ids: string[]) =>
    void run(async () => {
      const results = [];
      for (const id of ids)
        results.push(
          await call<{ status: string }>(base, '/sources/' + eid(id) + '/poll', 'POST'),
        );
      if (results.some((r) => r.status === 'cooldown'))
        setReceipt('采集源仍在冷却，请稍后刷新');
    });
  const act = (r: Item, action: string) =>
    void run(async () => {
      const result = await call<{ message?: string }>(
        base,
        '/items/' + eid(r.id) + '/action',
        'POST',
        { action, ...(action === 'dismiss' ? { scope: 'cluster' } : {}) },
      );
      setPinned(null);
      if (result.message) setReceipt(result.message);
    });
  const goto = (id: string) => {
    const request = ++focusRequest.current;
    setPinned(null);
    setMode('feed');
    setPriority('all');
    setCategory('');
    setSearch('');
    setQ('');
    setHours((brief?.effective_window_hours ?? Number(briefHours)) <= 2 ? '6' : '24');
    setOffset(0);
    setFocus(id);
    void call<{ items: Item[] }>(
      base,
      '/feed?mode=clusters&hours=168&limit=1&cluster_id=' + eid(id),
    )
      .then((r) => {
        if (request !== focusRequest.current) return;
        setPinned(r.items[0] || null);
        if (!r.items[0]) setReceipt('该事件暂不可用');
      })
      .catch(() => {
        if (request === focusRequest.current) setReceipt('该事件暂不可用');
      });
  };
  const sourceCount = sources.filter((s) => s.enabled).length;
  const visibleCount = mode === 'feed' ? rows.length : boards.reduce((n, b) => n + b.count, 0);
  const categories = [
    ...new Set([
      '',
      '模型与发布',
      '限时活动与羊毛',
      'Agent 与开发工具',
      '研究与前沿突破',
      ...sources.map((s) => s.category),
    ]),
  ];
  return (
    <main className="radar-page" aria-label="情报雷达">
      <div className="radar-toolbar">
        <header className="radar-topline">
          <div className="radar-brand">
            <h2>情报雷达</h2>
            <div className="radar-segments" aria-label="视图切换">
              <button aria-pressed={mode === 'feed'} onClick={() => setMode('feed')}>
                情报流
              </button>
              <button aria-pressed={mode === 'boards'} onClick={() => setMode('boards')}>
                分平台看板
              </button>
            </div>
          </div>
          {connected && (
            <small className="radar-stats">
              {mode === 'feed' ? '本页' : '共'} {visibleCount} 条 · {sourceCount} 源启用
            </small>
          )}
        </header>
        {connected && (
          <nav className="radar-filters" aria-label="情报筛选">
            <input
              type="search"
              aria-label="搜索情报"
              placeholder="搜索标题、关键词…"
              maxLength={256}
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <select
              aria-label="优先级"
              value={priority}
              onChange={(e) => setPriority(e.target.value)}
            >
              {Object.entries({
                all: '全部优先级',
                P0: 'P0 突发',
                P1: 'P1 重点',
                P2: 'P2 常规',
                star: '星标',
              }).map(([v, n]) => (
                <option value={v} key={v}>
                  {n}
                </option>
              ))}
            </select>
            <select
              aria-label="分类"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              {categories.map((v) => (
                <option key={v} value={v}>
                  {v || '全部分类'}
                </option>
              ))}
            </select>
            <select
              aria-label="时间窗"
              value={hours}
              onChange={(e) => setHours(e.target.value)}
            >
              {['1', '6', '24', '168'].map((v) => (
                <option key={v} value={v}>
                  {v === '168' ? '近 7 天' : '近 ' + v + ' 小时'}
                </option>
              ))}
            </select>
            <div className="radar-command">
              <button
                className="radar-primary"
                disabled={busy}
                onClick={() => void run(() => call(base, '/poll-all', 'POST'))}
              >
                立即刷新
              </button>
              <button onClick={() => setDrawer(true)}>源与规则</button>
            </div>
          </nav>
        )}
      </div>
      {!connected ? (
        <p className="radar-empty">雷达服务未连接</p>
      ) : (
        <div className="radar-body">
          {error && (
            <div className="radar-error" role="alert">
              {error} <button onClick={() => reload((n) => n + 1)}>重新读取</button>
            </div>
          )}
          {health.errors.length > 0 && (
            <div className="radar-notice">
              <details>
                <summary>{health.errors.length} 个采集源异常</summary>
                <ul>
                  {health.errors.map((h) => (
                    <li key={h.source_id}>
                      <strong>{h.name}</strong>：{h.last_error}
                    </li>
                  ))}
                </ul>
              </details>
              <button
                disabled={busy}
                onClick={() => poll(health.errors.map((h) => h.source_id))}
              >
                重试
              </button>
            </div>
          )}
          {receipt && <small role="status">{receipt}</small>}
          <RadarBriefStrip
            brief={brief}
            windowHours={briefHours}
            setWindow={setBriefHours}
            busy={busy}
            refresh={() =>
              void run(() => call(base, '/brief/refresh?window_hours=' + briefHours, 'POST'))
            }
            focus={goto}
          />
          {mode === 'feed' ? (
            <>
              <RadarTimelineView
                rows={
                  pinned &&
                  focus === pinned.cluster_id &&
                  !rows.some((r) => r.cluster_id === focus)
                    ? [pinned, ...rows]
                    : rows
                }
                focus={focus}
                act={act}
                busy={busy}
              />
              <nav className="radar-pagination" aria-label="情报分页">
                {offset > 0 && (
                  <button onClick={() => setOffset(Math.max(0, offset - pageSize))}>
                    上一页
                  </button>
                )}
                {rows.length === pageSize && (
                  <button onClick={() => setOffset(offset + pageSize)}>下一页</button>
                )}
              </nav>
            </>
          ) : (
            <RadarBoardView boards={boards} busy={busy} poll={poll} />
          )}
          {drawer && (
            <RadarConfigDrawer
              base={base}
              sources={sources}
              busy={busy}
              run={run}
              close={() => setDrawer(false)}
            />
          )}
        </div>
      )}
    </main>
  );
}
