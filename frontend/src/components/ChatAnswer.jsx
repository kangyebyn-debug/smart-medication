import { formatChatAnswer } from "../utils/chatAnswerFormat";

export default function ChatAnswer({ content, candidate = false, onSelect, disabled = false }) {
  const blocks = formatChatAnswer(content, { candidate });
  return (
    <div className="whitespace-pre-wrap break-words text-base leading-7 [overflow-wrap:anywhere]">
      {blocks.map((block, index) => {
        if (block.type === "gap") return <div key={index} aria-hidden="true" className="h-3" />;
        if (block.type === "list") return (
          <ol key={index} className="my-3 list-none space-y-2">
            {block.items.map((item, itemIndex) => {
              const row = (
                <>
                  <span className="min-w-[1.25em] shrink-0 font-bold tabular-nums text-brand">{item.number}.</span>
                  <span className="min-w-0 flex-1">
                    <span className="block">{item.text}</span>
                    {item.productCode && <span className="block text-sm leading-6 text-muted">{item.productCode}</span>}
                  </span>
                </>
              );
              const rowClass = `flex items-start gap-2 ${candidate ? "min-h-11 rounded-xl border border-transparent px-2 py-2" : ""}`;
              return (
                <li key={itemIndex} value={Number(item.number)}>
                  {candidate && onSelect ? (
                    <button type="button" aria-label={`${item.number}번 선택: ${item.text}`} onClick={() => onSelect(item.number)} disabled={disabled} className={`${rowClass} w-full text-left hover:border-brand hover:bg-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand disabled:opacity-50 disabled:hover:border-transparent disabled:hover:bg-transparent`}>
                      {row}
                    </button>
                  ) : <div className={rowClass}>{row}</div>}
                </li>
              );
            })}
          </ol>
        );
        if (block.type === "source" || block.type === "scope") return (
          <p key={index} className={block.type === "source" ? "mt-3 border-t border-dashed border-line pt-3" : undefined}>
            <strong>{block.label}</strong>{block.text}
          </p>
        );
        return <p key={index} className={block.type === "disclaimer" ? "mt-3 text-sm leading-6 text-muted" : undefined}>{block.text}</p>;
      })}
    </div>
  );
}
