const SOURCE_HOST = "apis.data.go.kr";
const URL_CANDIDATE = /[a-z][a-z\d+.-]*:\/\/[^\s<>"'`]+|apis\.data\.go\.kr[^\s<>"'`]*/gi;
const CLOSING_BRACKETS = { ")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "》": "《" };

function withoutTrailingPunctuation(candidate) {
  let text = candidate;
  while (text) {
    const last = text.at(-1);
    if (/[.,!?;:，。！？；：…]/u.test(last)) {
      text = text.slice(0, -1);
      continue;
    }
    const opening = CLOSING_BRACKETS[last];
    if (opening && text.split(last).length > text.split(opening).length) {
      text = text.slice(0, -1);
      continue;
    }
    break;
  }
  return text;
}

// 출처 표시만 링크로 바꾸고 HTML/Markdown 해석이나 원문 수정은 하지 않는다.
export function splitChatSourceLinks(content) {
  const parts = [];
  let cursor = 0;
  for (const match of content.matchAll(URL_CANDIDATE)) {
    const start = match.index;
    // 이메일·다른 URL의 경로·javascript: 등에 붙은 bare host는 출처가 아니다.
    if (start > 0 && /[\p{L}\p{N}_@./\\:+-]/u.test(content[start - 1])) continue;
    const text = withoutTrailingPunctuation(match[0]);
    let url;
    try {
      url = new URL(/^[a-z][a-z\d+.-]*:\/\//i.test(text) ? text : `https://${text}`);
    } catch {
      continue;
    }
    if (!["http:", "https:"].includes(url.protocol) || url.hostname !== SOURCE_HOST || url.username || url.password) continue;
    if (start > cursor) parts.push({ type: "text", text: content.slice(cursor, start) });
    parts.push({ type: "link", text, href: url.href });
    cursor = start + text.length;
  }
  if (cursor < content.length || parts.length === 0) parts.push({ type: "text", text: content.slice(cursor) });
  return parts;
}
