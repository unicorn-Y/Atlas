import { t } from '../services/i18n';
import MemlibBrowser from '../components/memory/MemlibBrowser';

export default function MemoryPage({
  apiBaseUrl,
  connected,
  onToast,
}: {
  apiBaseUrl: string;
  connected: boolean;
  onToast: (text: string) => void;
}) {
  return <div className="screen page"><div className="page-inner flex min-h-0 flex-1 flex-col">
    <header className="page-head shrink-0"><div><h1>{t(`记忆`)}</h1><p>{t(`你说过的、它做过的、它替你记住的，都在这里。`)}</p></div></header>
    <MemlibBrowser apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} />
  </div></div>;
}