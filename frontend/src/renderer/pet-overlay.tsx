import { localizeTable, t } from './services/i18n';
import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { X } from 'lucide-react';
import { PetAvatar, type PetAppearance } from './components/PetAvatar';
import { api } from './services/api';
import { Button } from './ui/Button';
import './desktop-surface';
import './pet-overlay.css';

type Pet = PetAppearance & { id: string };
type Catalog = { pets: Pet[]; active_id: string };
const labels = localizeTable({ idle: '陪伴中', running: '正在帮忙', waiting: '等你处理' } as const);

function PetOverlay() {
  const [pet, setPet] = useState<Pet>();
  const [state, setState] = useState<keyof typeof labels>('idle');
  const desktop = window.atlasDesktop;
  const apiBaseUrl = desktop?.apiBaseUrl ?? 'http://127.0.0.1:8765';
  useEffect(() => {
    let request: AbortController | undefined;
    const refresh = () => {
      request?.abort();
      const controller = new AbortController();
      request = controller;
      void api<Catalog>(apiBaseUrl, '/api/pets', { signal: controller.signal }).then(({ pets, active_id }) => {
        if (!controller.signal.aborted) setPet(pets.find((item) => item.id === active_id) ?? pets[0]);
      }).catch(() => undefined);
    };
    const offState = desktop?.onPetOverlayStateChange?.(setState);
    const offRefresh = desktop?.onPetOverlayRefresh?.(refresh);
    desktop?.readyPetOverlay?.();
    refresh();
    return () => { offState?.(); offRefresh?.(); request?.abort(); };
  }, [apiBaseUrl, desktop]);
  const name = pet?.name || 'Atlas 小伙伴';
  const hide = () => desktop?.hidePetOverlay?.();
  return <main className="pet" data-status={state} aria-label={t("Atlas 桌宠")} onKeyDown={(event) => { if (event.key === 'Escape') hide(); }}>
    <Button size="icon-sm" variant="ghost" className="pet-close desktop-float" aria-label={t("隐藏桌宠")} title={t("隐藏桌宠（Esc）")} onClick={hide}><X aria-hidden="true" /></Button>
    <PetAvatar pet={pet} apiBaseUrl={apiBaseUrl} />
    <div className="pet-caption desktop-float">
      <span className="pet-name" title={name}>{name}</span>
      <span className="pet-state" role="status"><i aria-hidden="true" />{labels[state]}</span>
    </div>
  </main>;
}

createRoot(document.getElementById('root')!).render(<PetOverlay />);
