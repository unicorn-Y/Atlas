import { useEffect, useRef, useState } from 'react';
import { call, eid, sourceNames, type Source, type Run } from './radarApi';
function requestError(error: unknown, fallback: string) {
  const message = error instanceof Error ? error.message : '';
  if (/^HTTP (401|403)\b/.test(message)) return '跨端口或鉴权受限，请在同源地址使用。';
  if (error instanceof TypeError || /network|failed to fetch/i.test(message))
    return '网络连接失败，请检查雷达服务与网络后重试。';
  return fallback;
}
type Preview = {
  matched_count: number;
  blocked_count: number;
  total: number;
  samples: { id: string; title: string }[];
};
function Editor({ s, base, run, busy }: { s: Source; base: string; run: Run; busy: boolean }) {
  const [interval, setInterval] = useState(s.poll_interval_sec),
    [value, setValue] = useState('');
  const [field, setField] = useState(
    s.kind === 'telegram' ? 'channels' : s.kind === 'rss' ? 'url' : 'query',
  );
  const submit = () =>
    run(() =>
      call(base, '/sources/' + eid(s.id), 'PUT', {
        poll_interval_sec: interval,
        ...(value
          ? {
              config_json:
                field === 'channels'
                  ? { channels: value.split(/[,，\s]+/).filter(Boolean) }
                  : { [field]: value },
            }
          : {}),
      }),
    );
  return (
    <div className="radar-source">
      <label>
        <input
          disabled={busy}
          type="checkbox"
          checked={s.enabled}
          onChange={(e) => {
            const enabled = e.target.checked;
            void run(() => call(base, '/sources/' + eid(s.id), 'PUT', { enabled }));
          }}
        />
        <span>{s.name}</span>
      </label>
      <span className="radar-platform">{sourceNames[s.kind] || s.kind}</span>
      <details className="radar-source-settings">
        <summary>配置</summary>
        <div className="radar-source-fields">
          <label>
            采集间隔（秒）
            <input
              type="number"
              min="60"
              max="86400"
              value={interval}
              onChange={(e) => setInterval(Number(e.target.value))}
            />
          </label>
          {['telegram', 'rss', 'x_latest'].includes(s.kind) && (
            <label>
              {s.kind === 'x_latest' ? (
                <select
                  aria-label="X 来源类型"
                  value={field}
                  onChange={(e) => setField(e.target.value)}
                >
                  <option value="query">最新关键词</option>
                  <option value="list_id">List ID</option>
                  <option value="bridge_url">授权公开订阅 URL</option>
                </select>
              ) : s.kind === 'telegram' ? (
                '公开频道 ID'
              ) : (
                '公开订阅 URL'
              )}
              <input
                aria-label={'替换 ' + s.name + ' 配置'}
                placeholder="留空保留原配置"
                value={value}
                onChange={(e) => setValue(e.target.value)}
              />
            </label>
          )}
          <button disabled={busy} onClick={submit}>
            应用修改
          </button>
          {s.id.startsWith('custom-') && (
            <button
              disabled={busy}
              onClick={() => void run(() => call(base, '/sources/' + eid(s.id), 'DELETE'))}
            >
              删除此源
            </button>
          )}
          {s.kind === 'x_latest' && (
            <small>
              {s.has_credentials ? '已配置服务端授权' : '可选：服务端官方 API 授权或公开订阅'}
              ；不接受 Cookie。
            </small>
          )}
          {s.kind === 'playwright' && (
            <small>默认关闭。仅采集机主授权的公开 JSON 订阅，不读取个人浏览器或登录态。</small>
          )}
        </div>
      </details>
    </div>
  );
}
export default function RadarConfigDrawer({
  base,
  sources,
  run,
  busy,
  close,
}: {
  base: string;
  sources: Source[];
  run: Run;
  busy: boolean;
  close: () => void;
}) {
  const dlg = useRef<HTMLDialogElement>(null);
  const [tab, setTab] = useState('sources'),
    [rules, setRules] = useState(''),
    [loaded, setLoaded] = useState(false),
    [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState(''),
    [name, setName] = useState(''),
    [kind, setKind] = useState('rss'),
    [value, setValue] = useState('');
  const [prefix, setPrefix] = useState(''),
    [word, setWord] = useState('');
  useEffect(() => {
    const d = dlg.current;
    d?.showModal();
    return () => {
      d?.close();
    };
  }, []);
  useEffect(() => {
    let live = true;
    call<{ rules_text: string }>(base, '/rules')
      .then((x) => {
        if (live) {
          setRules(x.rules_text);
          setLoaded(true);
        }
      })
      .catch((err) => {
        if (live) setError(requestError(err, '规则读取失败'));
      });
    return () => {
      live = false;
    };
  }, [base]);
  useEffect(() => {
    if (tab !== 'rules' || !loaded) return;
    let live = true;
    setPreview(null);
    setError('');
    const t = setTimeout(() => {
      call<Preview>(base, '/rules/test', 'POST', { rules_text: rules })
        .then((x) => {
          if (live) {
            setPreview(x);
            setError('');
          }
        })
        .catch((err) => {
          if (live) {
            setPreview(null);
            setError(requestError(err, '试跑失败，请检查规则格式。'));
          }
        });
    }, 250);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [base, rules, tab, loaded]);
  const advanced = (s: Source) => ['playwright', 'x_latest'].includes(s.kind);
  const render = (s: Source) => <Editor key={s.id} s={s} base={base} run={run} busy={busy} />;
  return (
    <dialog
      ref={dlg}
      className="radar-config"
      onCancel={close}
      onClick={(e) => {
        if (e.target !== e.currentTarget) return;
        const r = e.currentTarget.getBoundingClientRect();
        if (
          e.clientX < r.left ||
          e.clientX >= r.right ||
          e.clientY < r.top ||
          e.clientY >= r.bottom
        )
          close();
      }}
      aria-label="源与规则"
    >
      <header className="radar-drawer-head">
        <h3>源与规则</h3>
        <button onClick={close}>关闭</button>
      </header>
      <nav className="radar-drawer-tabs">
        <button aria-pressed={tab === 'sources'} onClick={() => setTab('sources')}>
          采集源管理
        </button>
        <button aria-pressed={tab === 'rules'} onClick={() => setTab('rules')}>
          过滤与关键词规则
        </button>
      </nav>
      <div className="radar-drawer-body">
        {tab === 'sources' ? (
          <>
            {sources.filter((s) => !advanced(s)).map(render)}
            <details>
              <summary>可选高级源</summary>
              {sources.filter(advanced).map(render)}
            </details>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void run(async () => {
                  await call(base, '/sources', 'POST', {
                    name,
                    kind,
                    config_json:
                      kind === 'telegram'
                        ? { channels: value.split(/[,，\s]+/).filter(Boolean) }
                        : { url: value },
                  });
                  setName('');
                  setValue('');
                });
              }}
            >
              <h4>新增公开源</h4>
              <select
                aria-label="新来源类型"
                value={kind}
                onChange={(e) => setKind(e.target.value)}
              >
                <option value="rss">RSS / Atom / RSSHub</option>
                <option value="telegram">Telegram 公开频道</option>
              </select>
              <input
                required
                placeholder="源名称"
                aria-label="源名称"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
              <input
                required
                aria-label="订阅地址或频道 ID"
                placeholder={kind === 'rss' ? 'https://…' : '公开频道 ID，可用逗号分隔'}
                value={value}
                onChange={(e) => setValue(e.target.value)}
              />
              <button disabled={busy}>新增采集源</button>
            </form>
          </>
        ) : (
          <>
            <textarea
              aria-label="规则文本"
              value={rules}
              disabled={!loaded}
              onChange={(e) => setRules(e.target.value)}
            />
            <div className="radar-row">
              <select
                aria-label="规则类型"
                value={prefix}
                onChange={(e) => setPrefix(e.target.value)}
              >
                <option value="">普通词</option>
                <option value="+">+必须词</option>
                <option value="!">!屏蔽词</option>
                <option value="@">@主题上限</option>
              </select>
              <input
                aria-label="规则值"
                value={word}
                onChange={(e) => setWord(e.target.value)}
              />
              <button
                disabled={!word.trim() || !loaded}
                onClick={() => {
                  setRules((v) => v.trimEnd() + '\n' + prefix + word.trim());
                  setWord('');
                }}
              >
                追加到末组
              </button>
              <button
                disabled={busy || !loaded}
                onClick={() =>
                  void run(() => call(base, '/rules', 'PUT', { rules_text: rules }))
                }
              >
                保存规则
              </button>
            </div>
            <section className="radar-preview" aria-live="polite">
              <h3>试跑预览</h3>
              {preview && (
                <>
                  <small>
                    最近 {preview.total} 条 · 命中 {preview.matched_count} · 屏蔽{' '}
                    {preview.blocked_count}
                  </small>
                  <ul>
                    {preview.samples.slice(0, 5).map((r) => (
                      <li key={r.id}>{r.title}</li>
                    ))}
                  </ul>
                </>
              )}
            </section>
          </>
        )}
        {error && (
          <p className="radar-error" role="alert">
            {error}
          </p>
        )}
      </div>
    </dialog>
  );
}
