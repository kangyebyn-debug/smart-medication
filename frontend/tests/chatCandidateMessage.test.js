import assert from "node:assert/strict";
import test from "node:test";
import { getCandidateDisplayContent } from "../src/utils/chatCandidateMessage.js";

const intro = "‘가상약’의 제품을 확인해주세요. 번호 또는 정확한 제품명으로 답해주세요.";
const hint = " (선택 취소: 취소)";
const footer = `제품을 선택하기 전에는 근거 검색이나 복용 판단을 하지 않습니다.${hint}`;
const candidate = (count = 2) => [intro, ...Array.from({ length: count }, (_, index) =>
  `${index + 1}. 가상약${index + 1}정 (정 · 500mg) · 품목코드 ${202106092 + index}`), footer].join("\n");

test("서버의 2~8개 후보 안내에서만 취소 힌트를 버튼용으로 분리한다", () => {
  for (const count of [2, 7, 8]) {
    const content = candidate(count);
    assert.equal(getCandidateDisplayContent({ role: "assistant", content }), content.slice(0, -hint.length));
  }
});

test("선택 실패 뒤 다시 안내한 후보도 인식하고 나머지 원문은 유지한다", () => {
  const content = `선택을 확정하지 못했습니다.\n${candidate()}`;
  assert.equal(getCandidateDisplayContent({ role: "assistant", content }), content.slice(0, -hint.length));
});

test("후보가 없는 8개 초과 안내는 취소 힌트가 있어도 제외한다", () => {
  const content = "‘가상성분’에 해당하는 제품이 261개입니다. 후보가 8개를 넘어 일부 제품을 임의로 고르지 않습니다. 이 약의 더 구체적인 제품명·함량·제형을 알려주세요." + hint;
  assert.equal(getCandidateDisplayContent({ role: "assistant", content }), null);
});

test("일반 응답·취소 완료 응답·사용자 메시지는 후보 안내로 해석하지 않는다", () => {
  for (const message of [
    { role: "assistant", content: "약품 확인을 취소했습니다. 새 질문을 입력해주세요." },
    { role: "assistant", content: `출처와 일반 설명입니다.${hint}` },
    { role: "user", content: candidate() },
    { role: "assistant", content: "" }, null,
  ]) assert.equal(getCandidateDisplayContent(message), null);
});

test("서버 형식과 다른 번호·품목코드·후보 수·머리말·꼬리말은 제외한다", () => {
  for (const content of [candidate(1), candidate(9), candidate().replace("2. ", "3. "),
    candidate().replace("202106092", "unknown"), candidate().replace(intro, "후보를 선택해주세요."),
    candidate().replace(footer, "선택해주세요."), candidate() + "\n다른 설명"])
    assert.equal(getCandidateDisplayContent({ role: "assistant", content }), null);
});
