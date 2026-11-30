"""Deterministic public-product identification, separate from evidence retrieval.

Only names and ingredients from the approved public-data snapshot are searched.
No semantic similarity or language-model guess is allowed to choose a product.
"""

from contextlib import closing
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

from fastapi import HTTPException


BACKEND = Path(__file__).resolve().parents[2]
DEFAULT_INDEX_PATH = BACKEND / ".cache" / "drug-identity" / "products.sqlite3"
MAX_CANDIDATES = 8
MAX_MENTIONS = 4
SCHEMA_VERSION = 1


class ProductIdentityUnavailable(HTTPException):
    """An absent or damaged local snapshot must not become a zero-result claim."""

    def __init__(self):
        super().__init__(status_code=503, detail="약품 식별 데이터가 준비되지 않았습니다.")


class TooManyDrugMentions(HTTPException):
    def __init__(self):
        super().__init__(status_code=422, detail="한 번에 확인할 약은 4개 이하로 말씀해 주세요.")


def normalize_name(value: str) -> str:
    """Normalize spelling/spacing and common *written units*, never synonyms."""
    value = unicodedata.normalize("NFKC", value).casefold()
    # Both Korean spellings occur in official ITEM_NAME data for the same units.
    value = value.replace("마이크로그람", "마이크로그램").replace("밀리그람", "밀리그램")
    value = value.replace("그람", "그램")
    value = re.sub(r"(?<=\d)\s*mcg(?![a-z])", "마이크로그램", value)
    value = re.sub(r"(?<=\d)\s*mg(?![a-z])", "밀리그램", value)
    value = re.sub(r"(?<=\d)\s*ml(?![a-z])", "밀리리터", value)
    value = re.sub(r"(?<=\d)\s*g(?![a-z])", "그램", value)
    # Numeric separators distinguish 2.5 from 25 and 5/50 from 550.
    return re.sub(r"[^0-9a-z가-힣%./,-]+", "", value)


_WORD = re.compile(r"[가-힣A-Za-z0-9]+(?:[./,-][0-9]+[가-힣A-Za-z0-9]*)*%?", re.I)
_STRENGTH_WORD = re.compile(
    r"^\d+(?:[./,-]\d+)*(?:mg|mcg|ml|g|마이크로그램|마이크로그람|밀리그램|밀리그람|밀리리터|그램|그람|%)$", re.I
)
_UNIT_WORDS = {"mg", "mcg", "ml", "g", "마이크로그램", "마이크로그람", "밀리그램", "밀리그람", "밀리리터", "그램", "그람", "%"}
_FORM_WORDS = {"정", "캡슐", "연질캡슐", "시럽", "주사", "주사액", "주", "액", "크림", "연고", "산", "과립"}
_STRENGTH_NORM = re.compile(r"\d+(?:[./,-]\d+)*(?:마이크로그램|밀리그램|밀리리터|그램|%)")
_FOLLOWUP_ACTION = re.compile(
    r"^(?:먹|복용|투여|사용|마시|맞|처방|효능|효과|부작용|주의|금기|상호작용)"
)
_ATTACHED_INTENT = re.compile(
    r"^(?:먹는데|먹었는데|먹어도|복용중|복용했는데|효능(?:이|은)?|효과(?:가|는)?|부작용(?:이|은)?|주의사항(?:을|은)?|금기(?:가|는)?)$"
)
_GENERIC_WORDS = {
    "등록한", "나의", "내", "제", "약", "약을", "약은", "약이", "약과", "약들의",
    "약물", "약품", "복약", "질문", "조회", "결과", "결과를", "설명", "설명해주세요",
    "술", "술과", "함께", "같이", "먹어도", "먹었는데", "되는지", "되나요",
    "추측", "추측해주세요", "알려줘", "알려주세요", "어떤", "무슨", "이", "그",
    "설명해줘", "확인해줘", "확인해주세요", "먹어야", "할지", "되나", "될까",
    "의", "조합", "조합을", "주의사항", "주의사항을", "궁금해요",
}
_PARTICLES = ("으로", "에서", "에게", "한테", "까지", "부터", "처럼", "은요", "는요", "은", "는", "을", "를",
              "이", "가", "과", "와", "도", "에", "의", "만", "랑")


def _strip_particle(word: str) -> str:
    for particle in _PARTICLES:
        if word.endswith(particle) and len(word) - len(particle) >= 3:
            return word[:-len(particle)]
    return word


def _unknown_mention(word: str, next_word: str | None, *, standalone: bool = False) -> str | None:
    base = _strip_particle(word)
    if _STRENGTH_WORD.fullmatch(base) or base in _FORM_WORDS:
        return None
    if len(normalize_name(base)) < 3 or word in _GENERIC_WORDS or base in _GENERIC_WORDS:
        return None
    for suffix in ("상호작용", "주의사항", "부작용", "효능", "효과", "금기"):
        if base.endswith(suffix) and len(normalize_name(base[:-len(suffix)])) >= 3:
            return base[:-len(suffix)]
    if base.endswith("약") or any(base.endswith(form) for form in _FORM_WORDS):
        return base
    if next_word and (_FOLLOWUP_ACTION.match(next_word) or _STRENGTH_WORD.fullmatch(next_word)):
        return base
    if standalone:
        return base
    return None


def _possible_unknown(word: str, next_word: str | None) -> bool:
    return _unknown_mention(word, next_word) is not None


class _WordSpan:
    __slots__ = ("question", "begin", "finish")

    def __init__(self, question: str, begin: int, finish: int):
        self.question, self.begin, self.finish = question, begin, finish

    def start(self) -> int:
        return self.begin

    def end(self) -> int:
        return self.finish

    def group(self) -> str:
        return self.question[self.begin:self.finish]


def _generic_without_name(question: str) -> bool:
    """Keep old saved-drug questions working before an optional index is deployed.

    This is deliberately narrow. An unrecognized named medicine must reach the
    index so it becomes an honest zero result (or a 503 if the index is absent).
    """
    words = [match.group() for match in _WORD.finditer(question)]
    if not words or question.strip() in {"질문", "복약 질문"}:
        return True
    if any(_possible_unknown(word, words[i + 1] if i + 1 < len(words) else None)
           for i, word in enumerate(words)):
        return False
    if re.search(r"(?:등록한|나의|내|제)\s*약", question):
        # A named medicine can still appear after the generic saved-drug phrase.
        tail = re.split(r"(?:등록한|나의|내|제)\s*약(?:들의|들|을|과|은요|은)?", question, maxsplit=1)[-1]
        return all(word in _GENERIC_WORDS for word in _WORD.findall(tail))
    return question.strip() in {"술과 함께 먹어도 되는지 추측해주세요", "술과 함께 먹어도 되나요"}


def identify_drug_mentions(question: str) -> list[dict]:
    """Entry point for the chat router; generic saved-drug talk needs no index."""
    if _generic_without_name(question):
        return []
    return get_identity_index().identify(question)


class ProductIdentityIndex:
    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise ProductIdentityUnavailable()
        try:
            with closing(self._connect()) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise ProductIdentityUnavailable()
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ProductIdentityUnavailable()
                for table in ("products", "aliases"):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                  (table,)).fetchone() is None:
                        raise ProductIdentityUnavailable()
                if db.execute("SELECT 1 FROM products LIMIT 1").fetchone() is None:
                    raise ProductIdentityUnavailable()
                self.aliases = {row[0] for row in db.execute("SELECT DISTINCT alias FROM aliases")}
        except (sqlite3.Error, OSError):
            raise ProductIdentityUnavailable() from None

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return db

    @staticmethod
    def _row_product(row: sqlite3.Row) -> dict:
        return {
            "product_code": row["code"], "drug_name": row["drug_name"],
            "form": row["form"], "strength": row["strength"],
            "ingredients": json.loads(row["ingredients"]),
            "manufacturer": row["manufacturer"], "source": row["source"],
        }

    def get_product(self, code: str) -> dict | None:
        if not isinstance(code, str) or not code.strip():
            return None
        try:
            with closing(self._connect()) as db:
                row = db.execute("SELECT * FROM products WHERE code=?", (code.strip(),)).fetchone()
                return self._row_product(row) if row else None
        except (sqlite3.Error, OSError, ValueError):
            raise ProductIdentityUnavailable() from None

    @staticmethod
    def _fragments_match(name: str, mention: str) -> bool:
        fragments = [normalize_name(word) for word in _WORD.findall(mention)]
        substantive = [fragment for fragment in fragments if len(fragment) >= 3]
        if not substantive:
            return False
        for fragment in fragments:
            if not fragment:
                continue
            pattern = (r"(?<!\d)" if fragment[0].isdigit() else "") + re.escape(fragment)
            if not re.search(pattern, name):
                return False
        return True

    @staticmethod
    def _alias_codes(db: sqlite3.Connection, alias: str) -> set[str]:
        codes = {row[0] for row in db.execute(
            "SELECT code FROM aliases WHERE alias=?", (alias,)
        )}
        if db.execute(
            "SELECT 1 FROM aliases WHERE alias=? AND kind='brand' LIMIT 1", (alias,)
        ).fetchone():
            # A written brand can occur inside a longer official name
            # (e.g. a children's or cold variant). Include those for both
            # bare-brand questions and brand + strength/form refinement.
            codes.update(row[0] for row in db.execute(
                "SELECT code FROM products WHERE instr(name_norm,?)>0", (alias,)
            ))
        return codes

    def _matching_codes(self, mention: str) -> set[str]:
        norm = normalize_name(mention)
        if len(norm) < 3:
            return set()
        try:
            with closing(self._connect()) as db:
                exact = {row[0] for row in db.execute(
                    "SELECT code FROM aliases WHERE alias=? AND kind='name'", (norm,)
                )}
                if exact:
                    return exact
                codes = self._alias_codes(db, norm)
                if codes:
                    return codes
                # A brand or ingredient followed by strength/form is a narrower
                # search, never a license to drop the dose and accept the brand.
                prefixes = (alias for alias in self.aliases
                            if len(alias) >= 3 and norm.startswith(alias) and len(alias) < len(norm))
                base = max(prefixes, key=len, default="")
                if base:
                    candidates = self._alias_codes(db, base)
                    tail = norm[len(base):]
                    return {row["code"] for code in candidates
                            if (row := db.execute("SELECT code,name_norm,strength,form FROM products WHERE code=?",
                                                  (code,)).fetchone())
                            and self._tail_matches(row, tail)}
                # An unusual official-name fragment can still be searched, but
                # every supplied fragment must occur in the official name.
                if len(norm) >= 4:
                    first = max((normalize_name(word) for word in _WORD.findall(mention)),
                                key=len, default="")
                    if len(first) >= 3:
                        return {row["code"] for row in db.execute(
                            "SELECT code,name_norm FROM products WHERE instr(name_norm,?)>0", (first,)
                        ) if self._fragments_match(row["name_norm"], mention)}
                return set()
        except (sqlite3.Error, OSError):
            raise ProductIdentityUnavailable() from None

    @staticmethod
    def _tail_matches(row: sqlite3.Row, tail: str) -> bool:
        strength = _STRENGTH_NORM.search(tail)
        if strength:
            if strength.group() != normalize_name(row["strength"]):
                return False
            tail = tail[:strength.start()] + tail[strength.end():]
        if tail:
            return tail == normalize_name(row["form"])
        return strength is not None

    def search(self, mention: str) -> dict:
        """Return an exact count and at most eight distinguishable candidates."""
        codes = self._matching_codes(mention)
        candidates = []
        try:
            with closing(self._connect()) as db:
                # Product codes are stable and avoid loading thousands of rows
                # for a common ingredient such as acetaminophen.
                for code in sorted(codes)[:MAX_CANDIDATES]:
                    row = db.execute("SELECT * FROM products WHERE code=?", (code,)).fetchone()
                    if row:
                        candidates.append(self._row_product(row))
        except (sqlite3.Error, OSError, ValueError):
            raise ProductIdentityUnavailable() from None
        return {"mention": mention, "total": len(codes), "candidates": candidates}

    def matches(self, product_code: str, mention: str) -> bool:
        """Check a persisted or refined choice against current official identity."""
        return (self.get_product(product_code) is not None
                and product_code in self._matching_codes(mention))

    def _question_words(self, question: str) -> list[_WordSpan]:
        """Split compact 'A과B' only at a known/explicit medicine boundary."""
        pending = [_WordSpan(question, match.start(), match.end()) for match in _WORD.finditer(question)]
        result = []
        while pending:
            word = pending.pop(0)
            raw = word.group()
            split_at = None
            for pos in range(3, len(raw) - 3):
                if raw[pos] not in "과와랑":
                    continue
                left, right = raw[:pos], raw[pos + 1:]
                if (normalize_name(left) in self.aliases or _unknown_mention(left, None)) and right:
                    split_at = pos
                    break
            if split_at is None:
                result.append(word)
            else:
                result.append(_WordSpan(question, word.start(), word.start() + split_at))
                pending.insert(0, _WordSpan(question, word.start() + split_at + 1, word.end()))
        return result

    def identify(self, question: str) -> list[dict]:
        """Find non-overlapping names actually written in the question."""
        words = self._question_words(question)
        groups: list[tuple[int, str]] = []
        covered: set[int] = set()
        for i, word in enumerate(words):
            if i in covered:
                continue
            best: tuple[int, str] | None = None
            # Spaced product names may span words; a suffix particle may be
            # attached to the final word. Longest official alias wins.
            for end in range(i, min(i + 5, len(words))):
                combined = normalize_name(question[word.start():words[end].end()])
                for length in range(3, len(combined) + 1):
                    alias = combined[:length]
                    if alias in self.aliases and (best is None or length > len(best[1])):
                        best = (end, alias)
            if best is None:
                continue
            end, alias = best
            raw = question[word.start():words[end].end()]
            mention = raw
            if end == i:
                # Drop only an actual Korean particle. Arbitrary suffixes such
                # as another formulation, dose, or made-up brand are identity
                # constraints and must yield zero if not in the official name.
                matched_end = next((n for n in range(1, len(raw) + 1)
                                    if normalize_name(raw[:n]) == alias), None)
                if matched_end is not None and (raw[matched_end:] in _PARTICLES
                                                or _ATTACHED_INTENT.fullmatch(raw[matched_end:])):
                    mention = raw[:matched_end]
            # A strength or formulation is an identity constraint, not an
            # optional detail. Preserve it even if the brand alias is shorter.
            next_index = end + 1
            while next_index < len(words) and next_index <= end + 3:
                next_text = words[next_index].group()
                separated_unit = (re.fullmatch(r"\d+(?:[./,-]\d+)*", next_text)
                                  and next_index + 1 < len(words)
                                  and words[next_index + 1].group().casefold() in _UNIT_WORDS)
                if separated_unit:
                    mention = question[word.start():words[next_index + 1].end()]
                    next_index += 2
                elif _STRENGTH_WORD.fullmatch(next_text) or next_text in _FORM_WORDS:
                    mention = question[word.start():words[next_index].end()]
                    next_index += 1
                else:
                    break
            end = next_index - 1
            groups.append((word.start(), mention))
            covered.update(range(i, end + 1))

        for i, word in enumerate(words):
            if i in covered:
                continue
            next_word = words[i + 1].group() if i + 1 < len(words) else None
            after_connector = (i > 0 and i - 1 in covered and (
                words[i - 1].group().endswith(("과", "와", "랑"))
                or re.fullmatch(r"\s*[과와랑]\s*", question[words[i - 1].end():word.start()])
            ))
            mention = _unknown_mention(word.group(), next_word,
                                       standalone=len(words) == 1 or after_connector)
            if mention:
                groups.append((word.start(), mention))

        result = []
        seen = set()
        for _, mention in sorted(groups):
            norm = normalize_name(mention)
            if norm in seen:
                continue
            seen.add(norm)
            result.append(self.search(mention))
            if len(result) > MAX_MENTIONS:
                raise TooManyDrugMentions()
        return result


@lru_cache(maxsize=4)
def _index_for_path(path: str) -> ProductIdentityIndex:
    return ProductIdentityIndex(path)


def get_identity_index() -> ProductIdentityIndex:
    path = os.getenv("DRUG_IDENTITY_INDEX_PATH", "").strip() or str(DEFAULT_INDEX_PATH)
    return _index_for_path(str(Path(path).resolve()))
