import { t } from '../../services/i18n';
import { useState, type FormEvent } from 'react';
import { KeyRound, Plus, Trash2 } from 'lucide-react';
import type { KeySlotInfo } from '@atlas/backend-adapter';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';

interface KeyManagerProps {
  keys: KeySlotInfo[];
  busy?: boolean;
  /** Off when the Atlas backend is not connected. */
  disabled?: boolean;
  /** Returns true when the key was stored, so the inputs can be cleared. */
  onAdd: (secret: string, label: string) => Promise<boolean>;
  onRemove: (keyId: string) => void;
}

const shortId = (id: string) => (id.length > 12 ? `${id.slice(0, 4)}…${id.slice(-4)}` : id);

/** Human-readable remaining cooldown; the backend counts in epoch seconds. */
export function cooldownText(cooldownUntil?: number | null): string | null {
  if (!cooldownUntil) return null;
  const minutes = Math.ceil((cooldownUntil * 1000 - Date.now()) / 60000);
  if (minutes <= 0) return null;
  return minutes >= 60 ? `冷却中 · 约剩 ${Math.floor(minutes / 60)} 小时` : `冷却中 · 约剩 ${minutes} 分钟`;
}

/** Key slots of one provider: add, remove, and see pool status. Secrets are write-only. */
export default function KeyManager({ keys, busy, disabled, onAdd, onRemove }: KeyManagerProps) {
  const [secret, setSecret] = useState('');
  const [label, setLabel] = useState('');
  const field = 'h-9 w-full min-w-0 rounded-lg border border-line bg-sunken px-3 text-[13.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand';

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!secret.trim()) return;
    if (await onAdd(secret, label.trim())) { setSecret(''); setLabel(''); }
  };

  return <fieldset className="grid gap-2.5" disabled={disabled}>
    <legend className="text-[13px] font-medium text-fg-2">{t(`API 密钥（${keys.length}）`)}</legend>
    <p className="m-0 text-[12px] leading-[1.6] text-fg-3">{t(`密钥原文只保存在本机系统钥匙串里，保存后不会再显示。可以放多把：一把被限流时会自动换下一把。`)}</p>
    {keys.length > 0 && <div className="set-list">
      {keys.map((key) => {
        const cooldown = cooldownText(key.cooldown_until);
        return <div key={key.id} className="set-row">
          <span className="grid min-w-0 gap-0.5">
            <span className="flex min-w-0 items-center gap-2 truncate text-[12.5px] text-fg">
              <span className="truncate">{key.label || t("密钥")}</span>
              <code className="shrink-0 font-mono text-[11px] text-fg-3">{shortId(key.id)}</code>
            </span>
            <span className="min-w-0 text-[12px] text-fg-3 [overflow-wrap:anywhere]">
              {cooldown ? <b className="font-medium tabular-nums text-danger">{cooldown}</b> : t("可用")}
              {' · '}<span className="tabular-nums">{t(`调用 ${key.request_count ?? 0} 次`)}</span>
              {key.last_error ? t(` · 上次错误：${key.last_error}`) : ''}
            </span>
          </span>
          <Button variant="ghost" size="icon-sm" aria-label={t(`删除密钥 ${key.label || shortId(key.id)}`)} disabled={busy} title={t("删除这把密钥")} onClick={() => onRemove(key.id)}>
            <Trash2 />
          </Button>
        </div>;
      })}
    </div>}
    {!keys.length && <p className="m-0 text-[12.5px] text-fg-3">{t(`这一家还没有保存密钥。`)}</p>}
    <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => void submit(event)}>
      <div className="relative min-w-[200px] flex-1">
        <KeyRound size={14} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-fg-3" aria-hidden />
        <input type="password" autoComplete="new-password" required value={secret} disabled={disabled || busy}
          onChange={(event) => setSecret(event.target.value)} placeholder={t("粘贴密钥原文（sk-…）")} aria-label={t("密钥原文")}
          className={cn(field, 'pl-8')} />
      </div>
      <input value={label} disabled={disabled || busy} onChange={(event) => setLabel(event.target.value)} placeholder={t("备注名，如「主密钥」")} aria-label={t("密钥备注名")} className={cn(field, 'min-w-[140px] max-w-[200px] flex-1')} />
      <Button type="submit" variant="secondary" size="md" disabled={disabled || busy || !secret.trim()}><Plus />{t("添加密钥")}</Button>
    </form>
  </fieldset>;
}
