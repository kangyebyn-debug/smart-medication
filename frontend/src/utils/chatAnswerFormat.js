// 두 서버 경로의 DISCLAIMER와 정확히 일치하는 줄만 면책 서식으로 표시한다.
export const CHAT_DISCLAIMERS = [
  "이 응답은 공공 DUR 조회 결과를 설명한 참고 정보이며 의학적 진단이 아닙니다. 개인의 복용 안전성을 확정하지 않으며, 실제 복용 여부는 의사·약사와 상담하세요.",
  "이 응답은 식약처 공공 의약품 자료를 설명한 참고 정보이며 의학적 진단·처방이 아닙니다. 자료에 없는 병용금기나 개인의 복용 안전성을 판단하지 않습니다. 실제 복용 여부는 의사·약사와 상담하세요.",
];

// HTML/Markdown을 해석하지 않는 줄 단위 표시 모델. 원문 번호와 본문은 보존한다.
export function formatChatAnswer(content, { candidate = false } = {}) {
  const blocks = [];
  for (const text of content.split(/\r?\n/)) {
    const numbered = /^(\d+)\. (.*)$/u.exec(text);
    if (numbered) {
      const code = candidate ? /^(.*) · (품목코드 \d{9})$/u.exec(numbered[2]) : null;
      const item = { number: numbered[1], text: code ? code[1] : numbered[2] };
      if (code) item.productCode = code[2];
      if (blocks.at(-1)?.type !== "list") blocks.push({ type: "list", items: [] });
      blocks.at(-1).items.push(item);
    } else if (text === "") {
      blocks.push({ type: "gap" });
    } else if (CHAT_DISCLAIMERS.includes(text)) {
      blocks.push({ type: "disclaimer", text });
    } else if (text.startsWith("조회 범위:") || text.startsWith("출처:")) {
      const label = text.startsWith("조회 범위:") ? "조회 범위" : "출처";
      blocks.push({ type: label === "출처" ? "source" : "scope", label, text: text.slice(label.length) });
    } else {
      blocks.push({ type: "line", text });
    }
  }
  return blocks;
}
