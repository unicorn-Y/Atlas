import { t } from '../../services/i18n';
import { Monitor, RefreshCw } from 'lucide-react';
import TakeoverSection from '../devices/TakeoverSection';
import { useAtlasStore } from '../../store/useAtlasStore';
import { Button } from '../../ui/Button';
import { SectionTitle } from './shared';

/** Agent 详情「电脑」tab：这台机器的控制权状态 + 交接卡片（交给谁一目了然）。 */
export default function AgentComputerTab({ agent, onToast }: {
  agent: { id: string; name: string }; onToast: (text: string) => void;
}) {
  const selfDeviceId = useAtlasStore((state) => state.selfDeviceId);
  const devices = useAtlasStore((state) => state.devices);
  const loadDevices = useAtlasStore((state) => state.loadDevices);
  const self = devices.find((device) => device.id === selfDeviceId);
  return <div className="grid max-w-[680px] gap-4">
    <SectionTitle hint={t("需要屏幕和键鼠时在这里接管")}>{t(`电脑`)}</SectionTitle>
    <p className="m-0 text-[12.5px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">{t(`
 ${agent.name} 干需要屏幕和键鼠的活时，就在这台电脑上操作；你想插手就「我接管」，它会让出键鼠并停下来等你。
 `)}</p>
    <TakeoverSection selfDeviceId={selfDeviceId} agentId={agent.id} onToast={onToast} compact />
    <div className="flex flex-wrap items-center gap-2 rounded-xl bg-sunken px-3.5 py-2.5 text-[12px] text-fg-3 shadow-[inset_0_0_0_1px_var(--line)]">
      <Monitor size={13} className="shrink-0" />
      <span className="min-w-0 truncate" title={self ? `${self.display_name}${self.online ? '（在线）' : ''}` : undefined}>{self ? t(`本机：${self.display_name}${self.online ? '（在线）' : ''}`) : t("本机设备信息还没有读到。")}</span>
      <Button size="sm" variant="ghost" onClick={() => void loadDevices()} aria-label={t("刷新设备")}><RefreshCw size={13} />{t("刷新设备")}</Button>
    </div>
  </div>;
}