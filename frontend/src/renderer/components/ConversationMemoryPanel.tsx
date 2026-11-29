import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { api } from '../services/api';

type ConversationMemory = { metadata?: { use_memories?: boolean; generate_memories?: boolean } };
type DeviceMemory = { device_id: string; enabled: boolean; default_enabled: boolean; is_overridden: boolean };

/** The Atlas server's own machine is the local device in the device registry. */
const LOCAL_DEVICE_ID = 'self';

export default function ConversationMemoryPanel({ apiBaseUrl, conversationId }: { apiBaseUrl: string; conversationId: string }) {
  const [settings, setSettings] = useState({ use_memories: true, generate_memories: true });
  const [error, setError] = useState('');
  const [device, setDevice] = useState<DeviceMemory | null>(null);
  const [deviceError, setDeviceError] = useState('');
  const [deviceBusy, setDeviceBusy] = useState(false);
  useEffect(() => {
    let active = true;
    api<ConversationMemory>(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}`)
      .then((value) => { if (active) setSettings({ use_memories: value.metadata?.use_memories !== false, generate_memories: value.metadata?.generate_memories !== false }); })
      .catch((exc) => { if (active) setError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { active = false; };
  }, [apiBaseUrl, conversationId]);
  useEffect(() => {
    let active = true;
    api<DeviceMemory>(apiBaseUrl, `/api/memlib/settings/device?device_id=${encodeURIComponent(LOCAL_DEVICE_ID)}`)
      .then((value) => { if (active) setDevice(value); })
      .catch((exc) => { if (active) setDeviceError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { active = false; };
  }, [apiBaseUrl]);
  const update = async (key: keyof typeof settings, checked: boolean) => {
    const next = { ...settings, [key]: checked };
    setSettings(next); setError('');
    try { await api(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}`, { method: 'PUT', json: next }); }
    catch (exc) { setSettings(settings); setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const updateDevice = async (checked: boolean) => {
    if (!device || deviceBusy) return;
    const previous = device;
    setDevice({ ...device, enabled: checked, is_overridden: true });
    setDeviceError(''); setDeviceBusy(true);
    try {
      const next = await api<DeviceMemory>(apiBaseUrl, '/api/memlib/settings/device', {
        method: 'PUT',
        json: { device_id: LOCAL_DEVICE_ID, enabled: checked },
      });
      setDevice({ ...previous, ...next });
    } catch (exc) {
      setDevice(previous);
      setDeviceError(exc instanceof Error ? exc.message : String(exc));
    } finally { setDeviceBusy(false); }
  };
  return <>
    <section>
      <h3 className="m-0 text-[17px] font-semibold text-heading">{t(`本对话记忆`)}</h3>
      <p className="mt-1 mb-5 text-[13px] text-fg-3">{t("分别控制")} <span translate="no">Atlas</span> {t("是否在本对话读取已有记忆，以及是否从后续对话生成记忆。")}</p>
      <div className="grid gap-1 rounded-xl bg-sunken p-2">
        <label className="flex min-w-0 items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] text-fg hover:bg-hover"><input type="checkbox" className="shrink-0" checked={settings.use_memories} onChange={(event) => void update('use_memories', event.target.checked)} />{t("读取记忆")}</label>
        <label className="flex min-w-0 items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] text-fg hover:bg-hover"><input type="checkbox" className="shrink-0" checked={settings.generate_memories} onChange={(event) => void update('generate_memories', event.target.checked)} />{t("生成记忆")}</label>
        {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{t(`设置保存失败：${error}`)}</p>}
      </div>
    </section>
    <section className="mt-6">
      <h3 className="m-0 text-[17px] font-semibold text-heading">{t(`本设备记忆`)}</h3>
      <p className="mt-1 mb-5 text-[13px] text-fg-3">{t("关闭后这台设备不读取也不生成记忆；对话级开关仍然生效。该设置只影响本设备，不会同步到其他设备。")}</p>
      <div className="grid gap-1 rounded-xl bg-sunken p-2">
        <label className="flex min-w-0 items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] text-fg hover:bg-hover">
          <input type="checkbox" className="shrink-0" aria-label={t("本设备启用记忆")} disabled={!device || deviceBusy} checked={device?.enabled ?? true} onChange={(event) => void updateDevice(event.target.checked)} />
          {t("启用本设备记忆")}
        </label>
        {device && <p className="m-0 px-2.5 pb-1 text-[11.5px] text-fg-3">{device.is_overridden ? t("已覆盖本机默认值") : t(`跟随本机默认值（${device.default_enabled ? '开启' : '关闭'}）`)}</p>}
        {deviceError && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{t(`设备记忆设置保存失败：${deviceError}`)}</p>}
      </div>
    </section>
  </>;
}