const CANCEL_HINT = " (선택 취소: 취소)";
const CANDIDATE_FOOTER = `제품을 선택하기 전에는 근거 검색이나 복용 판단을 하지 않습니다.${CANCEL_HINT}`;

// API에 후보 상태 필드가 없으므로 기존 서버의 번호 목록 형식만 표시용으로 인식한다.
// 후보가 8개를 넘는 안내나 사용자가 붙여 넣은 문장에는 버튼을 만들지 않는다.
export function getCandidateDisplayContent(message) {
  if (message?.role !== "assistant" || typeof message.content !== "string") return null;
  const lines = message.content.split(/\r?\n/);
  if (lines[0] === "선택을 확정하지 못했습니다.") lines.shift();
  if (!/^‘.+’의 제품을 확인해주세요\. 번호 또는 정확한 제품명으로 답해주세요\.$/u.test(lines[0])
      || lines.at(-1) !== CANDIDATE_FOOTER) return null;
  const candidates = lines.slice(1, -1);
  if (candidates.length < 2 || candidates.length > 8 || !candidates.every((line, index) =>
    line.startsWith(`${index + 1}. `) && / · 품목코드 \d{9}$/u.test(line))) return null;
  return message.content.slice(0, -CANCEL_HINT.length);
}
