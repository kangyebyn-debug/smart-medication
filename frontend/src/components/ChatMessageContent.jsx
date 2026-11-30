import { splitChatSourceLinks } from "../utils/chatSourceLinks";

export default function ChatMessageContent({ content }) {
  return (
    <p className="whitespace-pre-wrap break-words text-base leading-7 [overflow-wrap:anywhere]">
      {splitChatSourceLinks(content).map((part, index) => part.type === "link" ? (
        <a key={index} href={part.href} target="_blank" rel="noopener noreferrer" className="rounded-sm text-brand underline underline-offset-2 hover:text-brand-dark focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand">
          {part.text}<span aria-hidden="true" className="ml-0.5">↗</span><span className="sr-only"> (새 탭에서 열기)</span>
        </a>
      ) : part.text)}
    </p>
  );
}
