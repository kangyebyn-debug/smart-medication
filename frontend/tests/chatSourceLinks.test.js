import assert from "node:assert/strict";
import test from "node:test";
import { splitChatSourceLinks } from "../src/utils/chatSourceLinks.js";

const links = (content) => splitChatSourceLinks(content).filter((part) => part.type === "link");
const originalText = (content) => splitChatSourceLinks(content).map((part) => part.text).join("");

test("실제 공공 데이터 출처 4종을 링크로 구분한다", () => {
  const sources = [
    "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService/getDrbEasyDrugList",
    "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/getDurPrdlstInfoList03",
    "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnDtlInq08",
    "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/getUsjntTabooInfoList03",
  ];
  const content = sources.map((source) => `출처: ${source}`).join("\n");
  assert.deepEqual(links(content).map((part) => part.href), sources);
  assert.equal(originalText(content), content);
});

test("HTTP/HTTPS와 bare 공식 호스트만 허용하고 bare 주소에는 HTTPS를 붙인다", () => {
  const content = "http://apis.data.go.kr/a HTTPS://APIS.DATA.GO.KR/b apis.data.go.kr/c apis.data.go.kr";
  assert.deepEqual(links(content).map((part) => part.href), [
    "http://apis.data.go.kr/a", "https://apis.data.go.kr/b", "https://apis.data.go.kr/c", "https://apis.data.go.kr/",
  ]);
  assert.equal(originalText(content), content);
});

test("유사 호스트·자격증명·위험 스킴·이메일·다른 URL 안의 주소는 링크로 만들지 않는다", () => {
  const content = [
    "https://apis.data.go.kr.evil.example/a", "https://sub.apis.data.go.kr/a",
    "https://apis.data.go.kr@evil.example/a", "https://evil.example@apis.data.go.kr/a",
    "apis.data.go.kr.evil.example/a", "https://apis.data.go.kr./a",
    "ftp://apis.data.go.kr/a", "javascript:apis.data.go.kr/a", "data:apis.data.go.kr/a",
    "//apis.data.go.kr/a", "user@apis.data.go.kr", "https://evil.example/apis.data.go.kr/a",
    "evil.example/https://apis.data.go.kr/a",
  ].join("\n");
  assert.deepEqual(links(content), []);
  assert.equal(originalText(content), content);
});

test("URL 뒤 괄호·쉼표·문장부호를 본문에 남긴다", () => {
  const source = "https://apis.data.go.kr/1471000/example";
  const content = `(${source}), [${source}]. ${source}。 ${source}！`;
  assert.deepEqual(links(content).map((part) => part.text), Array(4).fill(source));
  assert.equal(originalText(content), content);
});

test("주소 내부의 균형 잡힌 괄호와 쿼리 문자열은 보존한다", () => {
  const source = "https://apis.data.go.kr/path(part)?a=1&b=%EA%B0%80";
  const content = `출처: (${source}).`;
  assert.equal(links(content)[0].text, source);
  assert.equal(links(content)[0].href, source);
  assert.equal(originalText(content), content);
});

test("줄바꿈·공백·HTML/Markdown 원문을 수정하지 않는다", () => {
  const content = '<script>alert("x")</script>\n\n  **주의** [출처](https://apis.data.go.kr/a)\njavascript:alert(1)';
  assert.equal(originalText(content), content);
  assert.deepEqual(links(content).map((part) => part.text), ["https://apis.data.go.kr/a"]);
});

test("빈 본문과 링크가 없는 본문, 반복 호출도 그대로 처리한다", () => {
  assert.deepEqual(splitChatSourceLinks(""), [{ type: "text", text: "" }]);
  assert.deepEqual(splitChatSourceLinks("확인된 출처가 없습니다."), [{ type: "text", text: "확인된 출처가 없습니다." }]);
  const content = "https://apis.data.go.kr/a";
  assert.deepEqual(splitChatSourceLinks(content), splitChatSourceLinks(content));
});
