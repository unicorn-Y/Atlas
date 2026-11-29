import { Fragment, type ReactNode } from 'react';
import { AlertTriangle, LoaderCircle } from 'lucide-react';
import GenUiCard, { type GenUiCardProps } from './GenUiCard';
import { projectGenUiReferences } from './references';

/**
 * Renders one assistant reply that may contain `::visualize` directives.
 * Plain text goes back through the caller's Markdown renderer so streaming and
 * typography stay identical to messages without visuals.
 */
export default function GenUiMessageContent({ content, streaming = false, renderText, cardProps }: {
  content: string;
  streaming?: boolean;
  renderText: (text: string) => ReactNode;
  cardProps?: Omit<GenUiCardProps, 'reference'>;
}) {
  const parts = projectGenUiReferences(content, !streaming);
  const seenPaths = new Set<string>();
  return <>
    {parts.map((part, index) => {
      if (part.kind === 'text') return part.text ? <Fragment key={`text:${index}`}>{renderText(part.text)}</Fragment> : null;
      if (part.kind === 'pending') return <div key={`pending:${part.offset}`} role="status" className="my-3 flex items-center gap-2 rounded-xl border border-dashed border-line px-3.5 py-2.5 text-[12px] text-fg-3">
        <LoaderCircle size={13} className="animate-spin text-brand" />正在生成可视化…
      </div>;
      if (part.kind === 'invalid') return <div key={`invalid:${part.offset}`} role="alert" className="my-3 flex items-center gap-2 rounded-xl border border-line bg-panel px-3.5 py-2.5 text-[12px] text-fg-2">
        <AlertTriangle size={13} className="text-danger" />可视化引用无效，已隐藏原始引用。
      </div>;
      // Repeated references to one source file share a single card.
      if (seenPaths.has(part.reference.path)) return null;
      seenPaths.add(part.reference.path);
      return <GenUiCard key={`ui:${part.offset}`} reference={part.reference} {...cardProps} />;
    })}
  </>;
}
