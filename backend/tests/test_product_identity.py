"""Offline identity contracts: no embeddings, network calls, or guessed drugs."""

import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.services.product_identity import (
    ProductIdentityIndex, ProductIdentityUnavailable, TooManyDrugMentions,
    _index_for_path, get_identity_index, identify_drug_mentions,
)
from scripts.build_drug_identity_index import build_index, parse_ingredients


def permit(code: str, name: str, ingredient: str = "아세트아미노펜") -> dict:
    return {
        "ITEM_SEQ": code, "ITEM_NAME": name, "ENTP_NAME": "공식제약",
        "MATERIAL_NAME": f"총량 : 1정|성분명 : {ingredient}|분량 : 500|단위 : 밀리그램|규격 : KP",
        "EE_DOC_DATA": "Build output must not copy long medical documents.",
    }


def checkpoint(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE records(source TEXT,page INTEGER,pos INTEGER,code TEXT,payload TEXT)")
        rows = [
            permit("100", "타이레놀정500밀리그램"),
            permit("101", "타이레놀정100밀리그램"),
            permit("102", "부루펜정200밀리그램", "이부프로펜"),
            permit("103", "가상단일약정10밀리그램", "고유성분"),
            permit("104", "자렐토정2.5밀리그램", "리바록사반"),
            permit("105", "아모잘탄정5/50밀리그램", "복합성분"),
            permit("106", "소수검증정5005밀리그램", "고유성분"),
            permit("107", "타이레놀콜드정"),
            permit("108", "어린이타이레놀시럽"),
            permit("109", "우먼스타이레놀정"),
            permit("110", "어린이타이레놀산500밀리그램"),
        ]
        rows.extend(permit(str(200 + i), f"이부프로펜제제{i}정200밀리그램", "이부프로펜")
                    for i in range(10))
        with db:
            db.executemany("INSERT INTO records VALUES(?,?,?,?,?)", [
                ("permit", 1, i, row["ITEM_SEQ"], json.dumps(row, ensure_ascii=False))
                for i, row in enumerate(rows)
            ])
            db.execute("INSERT INTO records VALUES(?,?,?,?,?)", (
                "dur_products", 1, 0, "102", json.dumps({
                    "ITEM_SEQ": "102", "ITEM_NAME": "부루펜정200밀리그램",
                    "MATERIAL_NAME": "이부프로펜,,200,밀리그램,KP,", "ENTP_NAME": "공식제약",
                }, ensure_ascii=False)
            ))


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.source = self.directory / "checkpoint.sqlite3"
        self.output = self.directory / "products.sqlite3"
        checkpoint(self.source)
        self.report = build_index(self.source, self.output)
        self.index = ProductIdentityIndex(self.output)

    def tearDown(self):
        _index_for_path.cache_clear()
        self.tmp.cleanup()

    def test_public_projection_deduplicates_codes_and_excludes_long_documents(self):
        self.assertEqual(self.report["products"], 21)
        self.assertEqual(self.report["source_records"]["permit"], 21)
        self.assertEqual(self.report["source_records"]["dur_products"], 1)
        product = self.index.get_product("102")
        self.assertEqual(product["ingredients"], ["이부프로펜"])
        self.assertEqual(product["form"], "정")
        self.assertEqual(product["strength"], "200밀리그램")
        self.assertNotIn("Build output must not copy", self.output.read_bytes().decode("utf-8", errors="ignore"))
        with self.assertRaises(FileExistsError):
            build_index(self.source, self.output)

    def test_parses_only_explicit_official_ingredient_fields(self):
        self.assertEqual(parse_ingredients(
            "총량 : 1정|성분명 : 포도당|분량 : 10;총량 : 1정|성분명 : 염화나트륨|분량 : 9",
            "permit"), ["포도당", "염화나트륨"])
        self.assertEqual(parse_ingredients("이부프로펜,,200,밀리그램,KP,", "dur_products"),
                         ["이부프로펜"])
        self.assertEqual(parse_ingredients("undefined", "dur_products"), [])

    def test_one_many_zero_and_common_ingredient_cap(self):
        single = self.index.identify("가상단일약정10밀리그램 먹었는데")[0]
        self.assertEqual(single["total"], 1)
        self.assertEqual(single["candidates"][0]["product_code"], "103")
        self.assertEqual(self.index.search("타이레놀")["total"], 6)
        common = self.index.search("이부프로펜")
        self.assertEqual(common["total"], 11)
        self.assertEqual(len(common["candidates"]), 8)
        self.assertEqual(self.index.identify("아직없는약 먹었는데")[0]["total"], 0)

    def test_strength_is_constraint_and_wrong_dose_cannot_autoselect(self):
        exact = self.index.search("타이레놀정500밀리그램")
        self.assertEqual(exact["total"], 1)
        self.assertEqual(exact["candidates"][0]["product_code"], "100")
        strength_only = self.index.search("타이레놀 500mg")
        self.assertEqual(strength_only["total"], 2)
        self.assertEqual({candidate["product_code"] for candidate in strength_only["candidates"]},
                         {"100", "110"})
        self.assertEqual(self.index.search("타이레놀 250mg")["total"], 0)
        self.assertEqual(self.index.search("가상단일약 999mg")["total"], 0)
        for question in ("타이레놀 250mg 효능이 궁금해요", "부루펜 500 mg 효능",
                         "부루펜 500 밀리그램 효능", "가상단일약 999 mg 효능"):
            with self.subTest(question=question):
                groups = self.index.identify(question)
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0]["total"], 0)
                self.assertRegex(groups[0]["mention"], r"\d+")
        self.assertEqual(self.index.search("타이레놀 정 500mg")["total"], 1)

    def test_multiple_mentions_are_separate_and_over_four_is_refused(self):
        groups = self.index.identify("타이레놀과 부루펜 같이 먹어도 되나요")
        self.assertEqual([group["total"] for group in groups], [6, 1])
        self.assertEqual([group["mention"] for group in groups], ["타이레놀", "부루펜"])
        mixed = self.index.identify("타이레놀과 가짜브랜드 먹어도 되나요")
        self.assertEqual([group["total"] for group in mixed], [6, 0])
        with self.assertRaises(TooManyDrugMentions):
            self.index.identify("타이레놀 부루펜 이부프로펜 가상단일약정10밀리그램 아직없는약 먹었는데")

    def test_selected_product_must_still_match_original_mention(self):
        self.assertTrue(self.index.matches("100", "타이레놀"))
        self.assertFalse(self.index.matches("102", "타이레놀"))
        self.assertFalse(self.index.matches("100", "타이레놀 250mg"))
        self.assertFalse(self.index.matches("absent", "타이레놀"))

    def test_arbitrary_suffix_and_numeric_separators_cannot_change_identity(self):
        for question in ("부루펜시럽 효능", "부루펜가짜 효능", "부루펜999 효능",
                         "부루펜정200밀리그램가짜 효능", "자렐토정25밀리그램 효능",
                         "아모잘탄정550밀리그램 효능", "아모잘탄정5.50밀리그램 효능",
                         "소수검증 500.5mg 효능", "소수검증정500.5밀리그램 효능"):
            with self.subTest(question=question):
                groups = self.index.identify(question)
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0]["total"], 0)
        self.assertEqual(self.index.identify("자렐토정2.5밀리그램 효능")[0]["total"], 1)
        self.assertEqual(self.index.identify("아모잘탄정5/50밀리그램 효능")[0]["total"], 1)

    def test_joined_conjunction_preserves_both_products(self):
        for question in ("타이레놀과부루펜 효능", "부루펜와타이레놀 효능"):
            with self.subTest(question=question):
                groups = self.index.identify(question)
                self.assertEqual([group["total"] for group in groups], [6, 1] if question.startswith("타이레놀") else [1, 6])
        groups = self.index.identify("부루펜과없는약 효능")
        self.assertEqual([group["total"] for group in groups], [1, 0])
        for question in ("타이레놀과 블라블라", "타이레놀과블라블라"):
            with self.subTest(question=question):
                self.assertEqual([group["total"] for group in self.index.identify(question)], [6, 0])

    def test_generic_saved_drug_question_bypasses_absent_index(self):
        missing = self.directory / "missing.sqlite3"
        with patch.dict(os.environ, {"DRUG_IDENTITY_INDEX_PATH": str(missing)}):
            self.assertEqual(identify_drug_mentions("질문"), [])
            self.assertEqual(identify_drug_mentions("등록한 약들의 조회 결과를 설명해주세요."), [])
            self.assertEqual(identify_drug_mentions("술과 함께 먹어도 되는지 추측해주세요"), [])
            self.assertEqual(identify_drug_mentions("등록한 약의 주의사항을 알려줘"), [])
            self.assertEqual(identify_drug_mentions("나의 약 조합 설명해줘"), [])
            with self.assertRaises(ProductIdentityUnavailable):
                identify_drug_mentions("등록한 약과 타이레놀 알려줘")
            with self.assertRaises(ProductIdentityUnavailable):
                identify_drug_mentions("아직없는약 먹었는데")
            for question in ("아직없는정?", "아직없는정 500mg", "아직없는정은요?",
                             "가짜브랜드효능?", "가짜브랜드?"):
                with self.subTest(question=question), self.assertRaises(ProductIdentityUnavailable):
                    identify_drug_mentions(question)

    def test_unknown_explicit_product_is_zero_not_old_flow(self):
        for question in ("아직없는정?", "아직없는정 500mg", "아직없는정은요?",
                         "가짜브랜드효능?", "가짜브랜드?"):
            with self.subTest(question=question):
                groups = self.index.identify(question)
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0]["total"], 0)

    def test_strength_only_clarification_is_not_a_new_drug(self):
        for reply in ("500mg", "500 mg", "500 밀리그램", "정", "500mg 정"):
            with self.subTest(reply=reply):
                self.assertEqual(self.index.identify(reply), [])

    def test_missing_or_corrupt_snapshot_is_503_not_zero_candidates(self):
        with self.assertRaises(ProductIdentityUnavailable) as missing:
            ProductIdentityIndex(self.directory / "missing.sqlite3")
        self.assertEqual(missing.exception.status_code, 503)
        corrupt = self.directory / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a SQLite database")
        with self.assertRaises(ProductIdentityUnavailable) as damaged:
            ProductIdentityIndex(corrupt)
        self.assertEqual(damaged.exception.status_code, 503)
        with patch.dict(os.environ, {"DRUG_IDENTITY_INDEX_PATH": str(self.output)}):
            self.assertEqual(get_identity_index().get_product("103")["drug_name"],
                             "가상단일약정10밀리그램")


if __name__ == "__main__":
    unittest.main()
