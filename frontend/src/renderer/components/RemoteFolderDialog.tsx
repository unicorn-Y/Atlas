import { t } from '../services/i18n';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { LoaderCircle, Server } from 'lucide-react';
import { backend } from '../store/useAtlasStore';
import { Dialog } from '../ui/Dialog';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';

/** Pick a directory on another machine over SSH; the conversation then works there. */
export default function RemoteFolderDialog({ open, onClose, onChoose, current }: {
  open: boolean; onClose: () => void; onChoose: (workspace: string) => void; current?: string | null;
}) {
  const ACK_VERSION = 1;
  const [hosts, setHosts] = useState<Array<{ alias: string; hostname?: string; user?: string }>>([]);
  const [kind, setKind] = useState<'ssh' | 'wsl' | 'docker'>('ssh');
  const [host, setHost] = useState('');
  const [path, setPath] = useState('');
  const [acknowledged, setAcknowledged] = useState(() => {
    try { return localStorage.getItem('atlas.remote-boundary-ack-version') === String(ACK_VERSION); } catch { return false; }
  });
  const hostRef = useRef<HTMLInputElement>(null);
  const hostSelectRef = useRef<HTMLSelectElement>(null);
  const pathRef = useRef<HTMLInputElement>(null);
  const [check, setCheck] = useState<{ state: 'idle' | 'testing' | 'ok' | 'failed'; detail?: string }>({ state: 'idle' });

  useEffect(() => {
    if (!open) return;
    const match = current ? /^(ssh|wsl|docker):\/\/([^/]+)\/(.*)$/.exec(current) : null;
    if (match) { setKind(match[1] as 'ssh' | 'wsl' | 'docker'); setHost(match[2]); setPath(match[3]); }
    setCheck({ state: 'idle' });
    void backend.getSshHosts().then((list) => { setHosts(list); if (!match && list[0]) setHost((value) => value || list[0].alias); }).catch(() => setHosts([]));
  }, [open, current]);

  const test = async () => {
    if (!host.trim()) { (kind === 'ssh' && hosts.length ? hostSelectRef.current : hostRef.current)?.focus(); return; }
    if (kind !== 'ssh') { setCheck({ state: 'failed', detail: t(`${kind.toUpperCase()} 目录已支持登记；当前后端尚未提供该类型的连通性探测。`) }); return; }
    setCheck({ state: 'testing' });
    try {
      const result = await backend.testSsh(host);
      setCheck(result.ok ? { state: 'ok', detail: t(`连上了，对方是 ${result.os === 'windows' ? 'Windows' : result.os ?? t("未知系统")}`) } : { state: 'failed', detail: result.detail });
    } catch (exc) { setCheck({ state: 'failed', detail: exc instanceof Error ? exc.message : String(exc) }); }
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const cleaned = path.trim().replace(/\\/g, '/').replace(/^\/+/, '');
    if (!host.trim()) { (kind === 'ssh' && hosts.length ? hostSelectRef.current : hostRef.current)?.focus(); return; }
    if (!cleaned) { pathRef.current?.focus(); return; }
    if (!acknowledged) return;
    if (kind !== 'ssh') {
      setCheck({ state: 'failed', detail: t(`${kind.toUpperCase()} 工作区尚未通过后端连接能力验证，不能登记为可运行的远端目录。`) });
      (kind === 'wsl' || kind === 'docker') && hostRef.current?.focus();
      return;
    }
    onChoose(`${kind}://${host.trim()}/${cleaned}`);
    onClose();
  };

  const field = 'h-9 rounded-[9px] bg-sunken px-3 text-[13.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
  return <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }} label={t("远程目录")} className="w-[min(520px,calc(100vw-32px))] p-6">
    <form onSubmit={submit} className="grid gap-4 text-[13px] text-fg-2">
      <div>
        <h2 className="m-0 flex items-center gap-2 text-[16px] font-semibold text-heading"><Server size={17} className="text-brand" />{t("远程目录")}</h2>
        <p className="mt-1 mb-0 text-fg-3">{t(`选择连接来源。Atlas 只登记目标位置，不会复制或保存密码、令牌等凭据。`)}</p>
      </div>
      <label className="grid gap-1">{t("连接类型")}<select aria-label={t("连接类型")} value={kind} onChange={(event) => { setKind(event.target.value as 'ssh' | 'wsl' | 'docker'); setCheck({ state: 'idle' }); }} className={field}>
        <option value="ssh">{t(`SSH 主机`)}</option><option value="wsl">{t(`WSL 发行版`)}</option><option value="docker">{t(`Docker 容器`)}</option>
      </select></label>
      <label className="grid gap-1">{kind === 'ssh' ? t("主机") : kind === 'wsl' ? t("发行版") : t("容器")}
        {kind === 'ssh' && hosts.length
          ? <select ref={hostSelectRef} value={host} onChange={(event) => { setHost(event.target.value); setCheck({ state: 'idle' }); }} className={field}>
            {hosts.map((item) => <option key={item.alias} value={item.alias}>{item.alias}{item.hostname && item.hostname !== item.alias ? `（${item.user ? `${item.user}@` : ''}${item.hostname}）` : ''}</option>)}
          </select>
          : <input ref={hostRef} value={host} onChange={(event) => setHost(event.target.value)} placeholder={kind === 'ssh' ? 'ssh config 里的主机名' : kind === 'wsl' ? '例如 Ubuntu' : '例如 atlas-dev'} className={field} />}
      </label>
      <label className="grid gap-1">{t("目录")}<input ref={pathRef} value={path} onChange={(event) => setPath(event.target.value)} placeholder={t("D:/Atlas 或 /home/me/project")} className={field} /></label>
      {!acknowledged && <div role="group" aria-label={t("远程能力边界确认")} className="grid gap-2 rounded-lg border border-line bg-sunken p-3 text-[12px]">
        <strong>{t(`远程工作区能力说明（版本 ${ACK_VERSION}）`)}</strong><span>{t(`文件与命令将在所选远端环境执行。远端离线时操作会失败；不会自动改用本机目录。连接类型支持情况取决于后端能力。`)}</span>
        <Button type="button" variant="primary" onClick={() => { setAcknowledged(true); try { localStorage.setItem('atlas.remote-boundary-ack-version', String(ACK_VERSION)); } catch { /* session remains usable if storage is unavailable */ } }}>{t(`我已了解，继续`)}</Button>
      </div>}
      {check.state !== 'idle' && <p role="status" className={cn('m-0 rounded-lg px-3 py-2', check.state === 'ok' ? 'bg-ok-soft text-fg' : check.state === 'failed' ? 'bg-danger-soft text-danger' : 'bg-sunken text-fg-3')}>
        {check.state === 'testing' ? t("正在连接…") : check.detail}</p>}
      <div className="flex gap-2">
        <Button onClick={() => void test()} disabled={!host || check.state === 'testing'}>{t(`${check.state === 'testing' ? <LoaderCircle className="spin" /> : null}测试连接`)}</Button>
        <span className="flex-1" />
        <Button onClick={onClose}>{t(`取消`)}</Button>
        <Button type="submit" variant="primary" disabled={!host || !path.trim() || !acknowledged}>{t(`使用这个目录`)}</Button>
      </div>
    </form>
  </Dialog>;
}
