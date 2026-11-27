"""Synthetic public fixtures validate projection, not medical facts."""

from collections import Counter
import json
import random
import unittest

from app.services.voyage_dataset import (
    DUR_SOURCE, EASY_SOURCE, INTERACTION_SOURCE, PERMIT_SOURCE, build_product_chunks,
    public_text,
)


class CharacterTokenizer:
    def count(self, text):
        return len(text)


class VoyageDatasetTests(unittest.TestCase):
    code = "123456789"
    name = "가상약정"
    tokenizer = CharacterTokenizer()

    def easy(self, **fields):
        return {"itemSeq": self.code, "itemName": self.name, **fields}

    def product(self, **fields):
        return {"ITEM_SEQ": self.code, "ITEM_NAME": self.name, **fields}

    def relation(self, **fields):
        row = self.product(MIXTURE_ITEM_SEQ="987654321", MIXTURE_ITEM_NAME="가상상대약",
                           INGR_KOR_NAME="가상성분A", MIXTURE_INGR_KOR_NAME="가상성분B",
                           PROHBT_CONTENT="가상 금기사유 원문")
        row.update(fields)
        return row

    def build(self, **kwargs):
        return build_product_chunks(self.code, tokenizer=self.tokenizer, **kwargs)

    def assert_bounds(self, chunks, *, tokens=7000, metadata_bytes=38000):
        self.assertEqual(len({chunk["id"] for chunk in chunks}), len(chunks))
        for chunk in chunks:
            self.assertEqual(set(chunk), {"id", "text", "metadata"})
            self.assertEqual(set(chunk["metadata"]),
                             {"product_code", "drug_name", "chunk_type", "text", "source"})
            self.assertEqual(chunk["text"], chunk["metadata"]["text"])
            self.assertEqual(chunk["metadata"]["product_code"], self.code)
            self.assertIn(f"품목코드: {self.code}\n", chunk["text"])
            self.assertLessEqual(self.tokenizer.count(chunk["text"]), tokens)
            self.assertLessEqual(len(json.dumps(chunk["metadata"], ensure_ascii=False,
                                               separators=(",", ":")).encode("utf-8")),
                                 metadata_bytes)

    def test_projects_all_three_sources_and_keeps_caution_separate_from_dur(self):
        easy = self.easy(efcyQesitm="<p>효능 <b>원문</b> &amp; 설명</p>",
                         useMethodQesitm="용법 원문", intrcQesitm="주의 원문",
                         private_not_needed="must not appear")
        permit = self.product(EE_DOC_DATA="<DOC><PARAGRAPH>허가 효능</PARAGRAPH></DOC>",
                              UD_DOC_DATA="허가 용법", NB_DOC_DATA="허가 주의")
        dur = self.product(EE_DOC_DATA="DUR 효능", UD_DOC_DATA="DUR 용법",
                           NB_DOC_DATA="DUR 주의")
        chunks = self.build(easy_rows=[easy], permit_rows=[permit], dur_product_rows=[dur])
        self.assertEqual(len(chunks), 9)
        self.assertEqual(Counter(c["metadata"]["source"] for c in chunks),
                         {EASY_SOURCE: 3, PERMIT_SOURCE: 3, DUR_SOURCE: 3})
        self.assertNotIn("병용금기", str(chunks))
        self.assertNotIn("must not appear", str(chunks))
        self.assertIn("상호작용 관련 주의사항 (e약은요)", str(chunks))
        self.assertIn("효능 원문 & 설명", str(chunks))
        self.assert_bounds(chunks)

    def test_only_exact_codes_are_used_and_interaction_only_product_has_name(self):
        chunks = self.build(
            easy_rows=[self.easy(itemSeq="999", efcyQesitm="다른 약 효능")],
            permit_rows=[self.product(ITEM_SEQ="999", EE_DOC_DATA="다른 약 허가")],
            dur_product_rows=[self.product(ITEM_SEQ="999", NB_DOC_DATA="다른 약 주의")],
            interaction_rows=[self.relation(), self.relation(ITEM_SEQ="999")],
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["metadata"]["drug_name"], self.name)
        self.assertEqual(chunks[0]["metadata"]["source"], INTERACTION_SOURCE)
        self.assertNotIn("다른 약", str(chunks))
        self.assert_bounds(chunks)

    def test_deduplicates_same_source_body_but_preserves_different_sources(self):
        easy = self.easy(efcyQesitm="동일 원문")
        permit = self.product(EE_DOC_DATA="<DOC><PARAGRAPH>동일 원문</PARAGRAPH></DOC>")
        chunks = self.build(easy_rows=[easy, easy], permit_rows=[permit, permit],
                            dur_product_rows=[self.product(EE_DOC_DATA="동일 원문")])
        self.assertEqual(len(chunks), 3)
        self.assertEqual({c["metadata"]["source"] for c in chunks},
                         {EASY_SOURCE, PERMIT_SOURCE, DUR_SOURCE})
        self.assert_bounds(chunks)

    def test_unicode_token_split_preserves_every_normalized_character_in_order(self):
        body = "처방💊 e\u0301 문장입니다. 다음 문장\n" * 100
        normal = public_text(body)
        chunks = self.build(easy_rows=[self.easy(efcyQesitm=body)], max_tokens=90)
        self.assertGreater(len(chunks), 1)
        recovered = "".join(c["text"].split("정보 유형: 효능효과\n", 1)[1] for c in chunks)
        self.assertEqual(recovered, normal)
        self.assert_bounds(chunks, tokens=90)

    def test_metadata_byte_limit_includes_identity_and_json_escaping(self):
        body = "한글💊\\\"문자" * 200
        chunks = self.build(easy_rows=[self.easy(efcyQesitm=body)], max_metadata_bytes=500)
        self.assertGreater(len(chunks), 1)
        recovered = "".join(c["text"].split("정보 유형: 효능효과\n", 1)[1] for c in chunks)
        self.assertEqual(recovered, public_text(body))
        self.assert_bounds(chunks, metadata_bytes=500)

    def test_grouping_preserves_duplicates_and_separates_ingredient_and_reason(self):
        rows = [self.relation(), self.relation(),
                self.relation(MIXTURE_ITEM_SEQ="222", MIXTURE_ITEM_NAME="가상둘째약"),
                self.relation(PROHBT_CONTENT="별도의 금기사유"),
                self.relation(MIXTURE_INGR_KOR_NAME="별도성분")]
        chunks = self.build(interaction_rows=rows)
        self.assertEqual(len(chunks), 3)
        related = Counter()
        for chunk in chunks:
            head, entries = chunk["text"].split("\n상대 품목 목록:\n")
            reason = head.split("금기 사유:\n", 1)[1]
            ingredient = head.split("상대 약 성분: ", 1)[1].split("\n", 1)[0]
            related.update((ingredient, reason, entry) for entry in entries.splitlines())
        expected = Counter((row["MIXTURE_INGR_KOR_NAME"], row["PROHBT_CONTENT"],
                            f'- 품목코드: {row["MIXTURE_ITEM_SEQ"]} | 약품명: {row["MIXTURE_ITEM_NAME"]}')
                           for row in rows)
        self.assertEqual(related, expected)
        self.assert_bounds(chunks)

    def test_counterpart_lists_pack_without_losing_any_relationship(self):
        rows = [self.relation(MIXTURE_ITEM_SEQ=str(i), MIXTURE_ITEM_NAME=f"가상상대약{i}")
                for i in range(30)]
        chunks = self.build(interaction_rows=rows, max_tokens=170)
        self.assertGreater(len(chunks), 1)
        entries = Counter(line for c in chunks for line in c["text"].splitlines()
                          if line.startswith("- 품목코드:"))
        self.assertEqual(entries, Counter(f'- 품목코드: {r["MIXTURE_ITEM_SEQ"]} | 약품명: {r["MIXTURE_ITEM_NAME"]}'
                                          for r in rows))
        self.assertTrue(all("가상 금기사유 원문" in c["text"] for c in chunks))
        self.assert_bounds(chunks, tokens=170)

    def test_long_reason_repeats_counterpart_and_reconstructs_exactly(self):
        reason = "긴가상사유 💊. 다음문장\n" * 100
        chunks = self.build(interaction_rows=[self.relation(PROHBT_CONTENT=reason)],
                            max_tokens=230)
        self.assertGreater(len(chunks), 1)
        recovered = []
        for chunk in chunks:
            part = chunk["text"].split("금기 사유:\n", 1)[1].split("\n상대 품목 목록:\n", 1)[0]
            self.assertTrue(part.startswith("금기 사유 분할: "))
            recovered.append(part.split("\n", 1)[1])
            self.assertIn("가상상대약", chunk["text"])
            self.assertIn("가상성분A", chunk["text"])
            self.assertIn("가상성분B", chunk["text"])
        self.assertEqual("".join(recovered), public_text(reason))
        self.assert_bounds(chunks, tokens=230)

    def test_actual_counterpart_ingredient_field_is_used_without_guessed_fallback(self):
        row = self.relation(MIXTURE_INGR_KOR_NAME="실제공식필드", MIXTURE_INGR_NAME="잘못된필드")
        text = self.build(interaction_rows=[row])[0]["text"]
        self.assertIn("상대 약 성분: 실제공식필드", text)
        self.assertNotIn("잘못된필드", text)

    def test_multiline_counterpart_name_is_not_truncated_or_normalized_into_another_name(self):
        name = "가상상대약\n(수출용)"
        chunks = self.build(interaction_rows=[self.relation(MIXTURE_ITEM_NAME=name)])
        self.assertIn(f"약품명: {name}", chunks[0]["text"])
        self.assert_bounds(chunks)

    def test_identical_packed_chunks_keep_unique_repeatable_ids_for_duplicate_rows(self):
        row = self.relation()
        single = self.build(interaction_rows=[row])[0]
        budget = len(single["text"])
        chunks = self.build(interaction_rows=[row] * 20, max_tokens=budget)
        self.assertEqual(len(chunks), 20)
        self.assertEqual(len({c["text"] for c in chunks}), 1)
        self.assertEqual(chunks, self.build(interaction_rows=[dict(row) for _ in range(20)],
                                           max_tokens=budget))
        self.assert_bounds(chunks, tokens=budget)

    def test_unrelated_document_insertion_does_not_renumber_existing_ids(self):
        first = self.build(easy_rows=[self.easy(efcyQesitm="기존 효능")])
        second = self.build(easy_rows=[self.easy(efcyQesitm="새로운 효능"),
                                       self.easy(efcyQesitm="기존 효능")])
        self.assertIn(first[0], second)

    def test_empty_missing_reason_or_unassociated_rows_make_no_safety_claim(self):
        for kwargs in ({}, {"easy_rows": [self.easy()]},
                       {"interaction_rows": [self.relation(PROHBT_CONTENT=" ")]},
                       {"interaction_rows": [self.relation(MIXTURE_ITEM_NAME=None,
                                                           MIXTURE_INGR_KOR_NAME=None)]}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.build(**kwargs), [])

    def test_input_order_does_not_change_ids_or_chunks(self):
        easy = [self.easy(efcyQesitm="둘째 효능"), self.easy(efcyQesitm="첫째 효능")]
        rows = [self.relation(MIXTURE_ITEM_SEQ=str(i), MIXTURE_ITEM_NAME=f"상대약{i}")
                for i in range(25)]
        rows += [self.relation(PROHBT_CONTENT="다른 사유")]
        expected = self.build(easy_rows=easy, interaction_rows=rows, max_tokens=180)
        random.Random(10).shuffle(rows)
        self.assertEqual(expected, self.build(easy_rows=list(reversed(easy)),
                                              interaction_rows=rows, max_tokens=180))
        other = self.build(easy_rows=easy, interaction_rows=rows, max_tokens=181)
        self.assertNotEqual([c["id"] for c in expected], [c["id"] for c in other])

    def test_unfit_identity_malformed_xml_and_invalid_token_counts_fail_explicitly(self):
        for kwargs in ({"max_tokens": 1}, {"max_metadata_bytes": 10}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "cannot fit"):
                self.build(easy_rows=[self.easy(efcyQesitm="원문")], **kwargs)
        with self.assertRaisesRegex(ValueError, "XML"):
            self.build(permit_rows=[self.product(EE_DOC_DATA="<DOC><PARAGRAPH>")])
        class InvalidTokenizer:
            def count(self, text):
                return True
        with self.assertRaisesRegex(ValueError, "token count"):
            build_product_chunks(self.code, easy_rows=[self.easy(efcyQesitm="원문")],
                                 tokenizer=InvalidTokenizer())


if __name__ == "__main__":
    unittest.main()
