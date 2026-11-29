import GenUiCard from './GenUiCard';
import type { GenUiReference } from './references';

/**
 * The Visualize host: the same sandboxed Gen UI card reused inside a side
 * panel (Agent Canvas) where a `canvas.update` widget publishes a reference
 * instead of inline HTML.
 */
export default function VisualizeCard({ reference, onSendFollowUpMessage }: {
  reference: GenUiReference;
  onSendFollowUpMessage?: (message: string, title?: string) => void;
}) {
  return <GenUiCard reference={reference} onSendFollowUpMessage={onSendFollowUpMessage} className="my-0" />;
}
