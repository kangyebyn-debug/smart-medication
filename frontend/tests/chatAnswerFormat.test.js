import assert from "node:assert/strict";
import test from "node:test";
import { CHAT_DISCLAIMERS, formatChatAnswer } from "../src/utils/chatAnswerFormat.js";

test("연속 번호 줄만 묶고 불연속 번호·앞자리 0도 그대로 보존한다", () => {
  assert.deepEqual(formatChatAnswer("소개\n3. 셋\n07. 일곱\n끝\n9. 아홉"), [
    { type: "line", text: "소개" },
    { type: "list", items: [{ number: "3", text: "셋" }, { number: "07", text: "일곱" }] },
    { type: "line", text: "끝" },
    { type: "list", items: [{ number: "9", text: "아홉" }] },
  ]);
});

test("빈 줄마다 문단 간격을 두고 CRLF도 같은 줄 경계로 읽는다", () => {
  assert.deepEqual(formatChatAnswer("1. 앞\r\n\r\n\r\n2. 뒤\r\n"), [
    { type: "list", items: [{ number: "1", text: "앞" }] }, { type: "gap" }, { type: "gap" },
    { type: "list", items: [{ number: "2", text: "뒤" }] }, { type: "gap" },
  ]);
});

test("HTML·Markdown·URL과 번호 형식이 아닌 줄은 해석하지 않고 원문을 남긴다", () => {
  for (const text of ["<img src=x onerror=alert(1)>", "**강조** [링크](https://example.invalid)",
    "# 제목", "- 항목", "https://apis.data.go.kr/test", " 1. 들여쓴 줄", "1.공백없음", " "]) {
    assert.deepEqual(formatChatAnswer(text), [{ type: "line", text }]);
  }
  assert.deepEqual(formatChatAnswer("2. <strong>텍스트</strong> **그대로**"), [
    { type: "list", items: [{ number: "2", text: "<strong>텍스트</strong> **그대로**" }] },
  ]);
});

test("줄 시작의 정해진 조회 범위·출처 라벨만 본문과 분리한다", () => {
  assert.deepEqual(formatChatAnswer("조회 범위: 확인한 문서\n출처: 표시용 이름"), [
    { type: "scope", label: "조회 범위", text: ": 확인한 문서" },
    { type: "source", label: "출처", text: ": 표시용 이름" },
  ]);
  for (const text of ["설명 중 조회 범위: 문서", " 출처: 이름", "공식 출처: https://apis.data.go.kr/test", "주의: 그대로", "조회 범위는 여기"])
    assert.deepEqual(formatChatAnswer(text), [{ type: "line", text }]);
});

test("두 서버 DISCLAIMER와 정확히 같은 줄만 면책 서식으로 분류한다", () => {
  for (const text of CHAT_DISCLAIMERS) {
    assert.deepEqual(formatChatAnswer(text), [{ type: "disclaimer", text }]);
    for (const changed of [` ${text}`, `${text} `, `${text} 추가`, text.slice(0, -1)])
      assert.deepEqual(formatChatAnswer(changed), [{ type: "line", text: changed }]);
  }
});

test("인식된 후보에서만 끝의 품목코드를 분리하고 제품명·제형·함량을 보존한다", () => {
  const name = "가상약(가상성분) (정 · 500밀리그램)";
  const text = `2. ${name} · 품목코드 202106092`;
  assert.deepEqual(formatChatAnswer(text, { candidate: true }), [
    { type: "list", items: [{ number: "2", text: name, productCode: "품목코드 202106092" }] },
  ]);
  assert.deepEqual(formatChatAnswer(text), [
    { type: "list", items: [{ number: "2", text: `${name} · 품목코드 202106092` }] },
  ]);
  assert.deepEqual(formatChatAnswer("선택을 확정하지 못했습니다."), [
    { type: "line", text: "선택을 확정하지 못했습니다." },
  ]);
});
