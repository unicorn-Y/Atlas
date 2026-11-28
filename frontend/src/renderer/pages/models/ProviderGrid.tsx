import { t } from '../../services/i18n';
import type { ProviderState } from '@atlas/backend-adapter';
import { cn } from '../../ui/cn';

interface ProviderGridProps {
  providers: ProviderState[];
  selectedId: string;
  onSelect: (id: string) => void;
}

/** The supported model services; pick one to edit its endpoint, keys and model below. */
export default function ProviderGrid({ providers, selectedId, onSelect }: ProviderGridProps) {
  return <div role="listbox" aria-label={t("服务商列表")} className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
    {providers.map((provider) => <button key={provider.id} type="button" role="option" aria-selected={provider.id === selectedId}
      onClick={() => onSelect(provider.id)}
      className={cn('pressable flex min-w-0 flex-col gap-1.5 rounded-2xl bg-card p-3 text-left text-[13px] ring-1 ring-line',
        provider.id === selectedId ? 'bg-brand-soft ring-brand' : 'hover:bg-hover')}>
      <span className="flex min-w-0 items-center justify-between gap-2 font-medium text-fg">
        <span className="truncate">{provider.label}</span>
        {provider.configured && <span className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-ok-soft px-1.5 py-0.5 text-[10.5px] font-normal text-ok"><i className="size-1.5 rounded-full bg-ok" aria-hidden />{t("已配置")}</span>}
      </span>
      <span className="text-[11.5px] tabular-nums text-fg-3">{provider.configured ? t(`${provider.key_count} 把密钥`) : t("还没有密钥")}</span>
    </button>)}
    {!providers.length && <p className="col-span-full m-0 text-[12.5px] text-fg-3">{t(`还没读到服务商目录。连上 Atlas 后端后，这里会列出支持的服务商。`)}</p>}
  </div>;
}
