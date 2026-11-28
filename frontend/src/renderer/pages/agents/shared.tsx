import { t } from '../../services/i18n';
import type { ReactNode } from 'react';
import { HeartPulse, Radio } from 'lucide-react';
import { AGENT_STATUS_META } from '../../store/persistentSlice';
import type { AgentStatus, PersistentAgentRecord } from '../../services/persistentApi';
import { cn } from '../../ui/cn';

/** 输入框统一外观：和共享 composer / field 语言一致（rounded-lg、sunken、hairline）。 */
export const field = 'h-9 w-full rounded-lg bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] placeholder:text-fg-2 focus:shadow-[inset_0_0_0_1px_var(--brand)]';
export const fieldArea = 'w-full rounded-lg bg-sunken px-3 py-2 text-[13px] leading-[1.65] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] placeholder:text-fg-2 focus:shadow-[inset_0_0_0_1px_var(--brand)]';

/** 实感面：一张高不透明度卡片，顶缘受光 + 完整 hairline 描边。 */
export const surface = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';

/** fetch 层断连时说人话；其余错误原样返回。 */
export function friendlyError(text: string) {
  return text.toLowerCase().includes('failed to fetch') ? '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。' : text;
}

/** 状态徽标：idle | working | waiting_user | offline（§3 运行投影）。 */
export function StatusBadge({ status, className }: { status?: AgentStatus | string; className?: string }) {
  const meta = AGENT_STATUS_META[(status ?? 'offline') as AgentStatus] ?? AGENT_STATUS_META.offline;
  return <span className={cn('inline-flex shrink-0 items-center gap-1 text-[12px]', meta.className, className)}>
    <i className={cn('size-1.5 shrink-0 rounded-full', status === 'working' ? 'animate-pulse bg-brand' : status === 'waiting_user' ? 'bg-danger' : 'bg-current')} />
    {meta.label}
  </span>;
}

/** 列表行的 heartbeat / 渠道标记。 */
export function AgentMarkers({ agent }: { agent: PersistentAgentRecord }) {
  const channels = agent.agent?.channels ?? [];
  return <span className="flex shrink-0 items-center gap-1.5 text-fg-3">
    {agent.agent?.heartbeat?.enabled && <HeartPulse size={12} className="text-brand" aria-label={t("心跳已开启")} />}
    {channels.slice(0, 2).map((binding) => <Radio key={`${binding.channel}:${binding.target}`} size={12} aria-label={t(`渠道 ${binding.channel}`)} />)}
    {channels.length > 2 && <span className="tabular-nums text-[10.5px]">+{channels.length - 2}</span>}
  </span>;
}

/** 小节标题：一个可复用的 heading + 说明，替代散落的三四种字号。 */
export function SectionTitle({ children, hint, className }: { children: ReactNode; hint?: ReactNode; className?: string }) {
  return <div className={cn('flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5', className)}>
    <h3 className="m-0 text-[13.5px] font-semibold text-heading">{children}</h3>
    {hint && <span className="min-w-0 text-[12px] leading-[1.5] text-fg-3 [overflow-wrap:anywhere]">{hint}</span>}
  </div>;
}

/** 空态：说清下一步，而不是一块灰。 */
export function EmptyState({ icon, title, children, className }: { icon?: ReactNode; title: string; children?: ReactNode; className?: string }) {
  return <div className={cn('empty', className)}>
    {icon}
    <b>{title}</b>
    {children}
  </div>;
}