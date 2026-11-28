import { t } from '../services/i18n';
import { useCallback, useEffect, useRef, useState } from 'react';
import { AppWindow, PawPrint, RefreshCw, Trash2, Upload } from 'lucide-react';
import { PetAvatar, type PetAppearance } from '../components/PetAvatar';
import { api } from '../services/api';
import { Button } from '../ui/Button';
import { Dialog } from '../ui/Dialog';
import { PageState } from '../ui/PageState';
import { cn } from '../ui/cn';

type Pet = PetAppearance & { id: string; description: string; builtin: boolean; version: string };
type Catalog = { pets: Pet[]; active_id: string };

const fieldClass = 'h-9 min-w-0 rounded-lg border border-line bg-sunken px-2.5 text-[13px] text-fg placeholder:text-fg-2';

export default function PetsPanel({ apiBaseUrl, onToast, hatchOnOpen = false }: { apiBaseUrl: string; onToast: (message: string) => void; hatchOnOpen?: boolean }) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [loadError, setLoadError] = useState('');
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('');
  const [emoji, setEmoji] = useState('🐾');
  const [color, setColor] = useState('#8277f4');
  const [busy, setBusy] = useState(false);
  const [remove, setRemove] = useState<Pet | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const desktop = window.atlasDesktop;

  const refresh = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setLoadError('');
    try { setCatalog(await api<Catalog>(apiBaseUrl, '/api/pets', { signal })); }
    catch (cause) { if (!signal?.aborted) setLoadError(cause instanceof Error ? cause.message : String(cause)); }
    finally { if (!signal?.aborted) setLoading(false); }
  }, [apiBaseUrl]);

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    if (hatchOnOpen) nameRef.current?.focus();
  }, [hatchOnOpen]);

  const run = async (operation: () => Promise<Catalog>, success: string) => {
    setBusy(true);
    try {
      setCatalog(await operation());
      onToast(success);
      void desktop?.refreshPetOverlay?.().catch(() => onToast(t("目录已更新，请重新打开桌宠刷新预览。")));
      return true;
    } catch (cause) {
      onToast(t("桌宠操作失败：") + (cause instanceof Error ? cause.message : String(cause)));
      return false;
    } finally { setBusy(false); }
  };

  const hatch = async () => {
    const nickname = name.trim();
    if (!nickname) return;
    if (await run(() => api(apiBaseUrl, '/api/pets/hatch', { method: 'POST', json: { name: nickname, emoji, color } }), '已孵化并启用“' + nickname + '”')) setName('');
  };

  const install = async (file?: File) => {
    if (!file) return;
    const body = new FormData();
    body.append('file', file);
    await run(() => api(apiBaseUrl, '/api/pets/install', { method: 'POST', body }), '已安装“' + file.name + '”');
    if (fileRef.current) fileRef.current.value = '';
  };

  const active = catalog?.pets.find((pet) => pet.id === catalog.active_id);
  const showPreview = () => void desktop?.showPetOverlay?.().catch((cause) => onToast(t("打开桌宠失败：") + (cause instanceof Error ? cause.message : String(cause))));
  const locked = loading || busy;

  return <div className="grid min-w-0 max-w-4xl gap-7" data-testid="pets-panel">
    <section aria-label={t("桌宠预览")} className="flex min-w-0 flex-wrap items-center gap-3 rounded-2xl border border-line bg-card p-4">
      {active && <PetAvatar key={active.id} pet={active} apiBaseUrl={apiBaseUrl} />}
      <div className="min-w-0 flex-1 basis-40">
        <h2 className="m-0 text-[15px] font-semibold text-heading [overflow-wrap:anywhere]">{active?.name ?? t("桌面预览")}</h2>
        <p className="mb-0 mt-1 text-[12px] leading-relaxed text-fg-2">{desktop?.showPetOverlay ? t("桌宠随 Atlas 的任务状态变化。用 /pet 打开或隐藏。") : t("在 Atlas 桌面端可以把桌宠显示在桌面上。")}</p>
      </div>
      {desktop?.showPetOverlay && <Button onClick={showPreview}><AppWindow aria-hidden="true" />{t("在桌面显示")}</Button>}
    </section>

    <section aria-labelledby="pets-catalog-title" className="grid min-w-0 gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="pets-catalog-title" className="m-0 text-[15px] font-semibold text-heading">{t(`本地宠物目录`)}</h2>
        <div className="flex flex-wrap gap-1.5">
          <input ref={fileRef} type="file" accept=".zip,application/zip" hidden onChange={(event) => void install(event.target.files?.[0])} />
          <Button size="sm" disabled={locked} onClick={() => fileRef.current?.click()} title={t("导入含 manifest.json 的 ZIP 宠物包")}><Upload aria-hidden="true" />{t("导入 ZIP")}</Button>
          <Button size="icon-sm" variant="ghost" disabled={locked} onClick={() => void refresh()} aria-label={t("刷新目录")} title={t("刷新目录")}><RefreshCw aria-hidden="true" /></Button>
        </div>
      </div>
      {loading && !catalog && <PageState icon={RefreshCw} title={t("正在读取宠物目录…")} tone="loading" />}
      {loadError && <PageState icon={PawPrint} title={t("无法读取宠物目录")} tone="error" action={<Button size="sm" onClick={() => void refresh()}>{t(`重试`)}</Button>}>{loadError}</PageState>}
      {catalog && catalog.pets.length === 0 && <PageState icon={PawPrint} title={t("目录里还没有桌宠")}>{t(`可以孵化一只桌宠，或导入已有的 ZIP 宠物包。`)}</PageState>}
      {!!catalog?.pets.length && <ul className="m-0 min-w-0 list-none divide-y divide-line rounded-xl border border-line bg-card p-0">
        {catalog.pets.map((pet) => {
          const selected = catalog.active_id === pet.id;
          return <li key={pet.id} data-pet-id={pet.id} className="flex min-w-0 flex-wrap items-center gap-2.5 p-3">
            <div className="flex min-w-0 flex-1 basis-40 items-center gap-2.5 [--pet-size:38px]">
              <PetAvatar pet={pet} apiBaseUrl={apiBaseUrl} />
              <div className="min-w-0">
                <strong className="block text-[13px] text-heading [overflow-wrap:anywhere]">{pet.name}</strong>
                <p className="m-0 text-[12px] text-fg-2 [overflow-wrap:anywhere]">{pet.description || (pet.builtin ? t("内置桌宠") : t("本地宠物包"))}</p>
              </div>
            </div>
            <div className="flex min-h-7 items-center gap-2">
              {selected ? <span className="px-1.5 text-[12px] font-medium text-fg-2">{t(`使用中`)}</span> : <Button size="sm" disabled={locked} aria-label={'启用' + pet.name} onClick={() => void run(() => api(apiBaseUrl, '/api/pets/' + encodeURIComponent(pet.id) + '/active', { method: 'PUT' }), '已启用“' + pet.name + '”')}>{t(`启用`)}</Button>}
              {!pet.builtin && <Button size="icon-sm" variant="ghost" disabled={locked} aria-label={'移除' + pet.name} title={t("移除宠物")} onClick={() => setRemove(pet)}><Trash2 aria-hidden="true" /></Button>}
            </div>
          </li>;
        })}
      </ul>}
    </section>

    <section aria-labelledby="hatch-pet-title" className="grid min-w-0 gap-3">
      <h2 id="hatch-pet-title" className="m-0 text-[15px] font-semibold text-heading">{t(`孵化新桌宠`)}</h2>
      <form className="flex min-w-0 flex-wrap items-end gap-2.5" onSubmit={(event) => { event.preventDefault(); void hatch(); }}>
        <label className="grid min-w-0 flex-1 basis-36 gap-1.5 text-[12px] text-fg-2">{t("名字")}
          <input ref={nameRef} name="name" autoComplete="off" value={name} disabled={busy} onChange={(event) => setName(event.target.value)} maxLength={80} placeholder={t("例如，小云…")} className={fieldClass} required />
        </label>
        <label className="grid gap-1.5 text-[12px] text-fg-2">{t("表情")}
          <input name="emoji" autoComplete="off" value={emoji} disabled={busy} onChange={(event) => setEmoji(event.target.value)} maxLength={8} className={cn(fieldClass, 'w-16 text-center text-[17px]')} />
        </label>
        <label className="grid gap-1.5 text-[12px] text-fg-2">{t("主题色")}
          <input name="color" type="color" value={color} disabled={busy} onChange={(event) => setColor(event.target.value)} className={cn(fieldClass, 'w-14 px-1')} />
        </label>
        <Button type="submit" variant="primary" disabled={locked || !name.trim()} className="h-9">{t(`孵化并启用`)}</Button>
      </form>
    </section>

    {remove && <Dialog open withinParent label={t("移除桌宠")} initialFocus="button" onOpenChange={(open) => { if (!open) setRemove(null); }} className="w-[min(410px,calc(100vw-32px))] bg-overlay p-5">
      <h2 className="m-0 text-[18px] font-semibold text-heading [overflow-wrap:anywhere]">{t(`移除“${remove.name}”？`)}</h2>
      <p className="mt-2 text-[13px] text-fg-2">{t(`这会删除该桌宠的本地宠物包。`)}</p>
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <Button variant="ghost" onClick={() => setRemove(null)}>{t(`取消`)}</Button>
        <Button variant="danger" onClick={() => {
          void run(() => api(apiBaseUrl, '/api/pets/' + encodeURIComponent(remove.id), { method: 'DELETE' }), '已移除“' + remove.name + '”');
          setRemove(null);
        }}>{t("移除桌宠")}</Button>
      </div>
    </Dialog>}
  </div>;
}
