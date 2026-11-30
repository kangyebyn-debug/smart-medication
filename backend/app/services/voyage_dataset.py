"""Pure public-document projection for the full Voyage ingest; no API or user data."""

from collections import Counter, defaultdict
from html.parser import HTMLParser
import hashlib
import json
import re
import xml.etree.ElementTree as ET


EASY_SOURCE = "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService/getDrbEasyDrugList"
DUR_SOURCE = "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/getDurPrdlstInfoList03"
PERMIT_SOURCE = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnDtlInq08"
INTERACTION_SOURCE = "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/getUsjntTabooInfoList03"
CHUNK_TYPES = {"efficacy": "효능효과", "usage": "용법용량", "warnings": "주의사항",
               "interaction": "병용금기"}
WARNING_FIELDS = (("atpnWarnQesitm", "복용 전 경고"), ("atpnQesitm", "복용 시 주의사항"),
                  ("intrcQesitm", "상호작용 관련 주의사항 (e약은요)"),
                  ("seQesitm", "이상반응"), ("depositMethodQesitm", "보관 방법"))
CHUNKER_VERSION = "voyage-public-v1"


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "div", "li", "tr"):
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li", "tr"):
            self.parts.append("\n")


def public_text(value) -> str:
    """Normalize public HTML once; later token splitting preserves this text exactly."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Public document text must be a string.")
    parser = _TextParser()
    parser.feed(value)
    parser.close()
    return "\n".join(line for part in "".join(parser.parts).splitlines()
                     if (line := re.sub(r"\s+", " ", part).strip()))


def _permit_text(value) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("Permit document text must be a string.")
    if not value.lstrip().startswith("<DOC"):
        return public_text(value)
    try:
        root = ET.fromstring(value.strip())
    except ET.ParseError:
        raise ValueError("Invalid public permit document XML.") from None
    if root.tag != "DOC":
        raise ValueError("Invalid public permit document root.")
    paragraphs = root.findall(".//PARAGRAPH") or [root]
    return "\n".join(text for paragraph in paragraphs
                     if (text := public_text("".join(paragraph.itertext()))))


def _code(value) -> str:
    if type(value) not in (str, int):
        return ""
    return str(value).strip()


def _matching(rows, code, field):
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Public document rows must be objects.")
        if _code(row.get(field)) == code:
            yield row


def _header(code, name, kind):
    return f"약품명: {name}\n품목코드: {code}\n정보 유형: {CHUNK_TYPES[kind]}\n"


def _metadata(code, name, kind, source, text):
    return {"product_code": code, "drug_name": name, "chunk_type": CHUNK_TYPES[kind],
            "text": text, "source": source}


def _split_to_fit(body, accepts):
    """Slice Python Unicode characters, never tokenizer.decode or strip each piece."""
    pieces = []
    while body:
        if accepts(body):
            pieces.append(body)
            break
        low, high, best = 1, len(body), 0
        while low <= high:
            middle = (low + high) // 2
            if accepts(body[:middle]):
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if not best:
            raise ValueError("Public identity or relation cannot fit the chunk budget.")
        boundary = max(body.rfind("\n", 0, best), body.rfind(". ", 0, best))
        if boundary >= best // 2 and accepts(body[:boundary + 1]):
            best = boundary + 1
        pieces.append(body[:best])
        body = body[best:]
    return pieces


def build_product_chunks(product_code, *, easy_rows=(), dur_product_rows=(), permit_rows=(),
                         interaction_rows=(), tokenizer, max_tokens=7000,
                         max_metadata_bytes=38000) -> list[dict]:
    """Project exact-code official rows, group DUR evidence, and bound every chunk.

    ``tokenizer.count(text)`` must count the actual Voyage document input. A failed
    upstream request must be handled by the collector, not represented by empty rows.
    Identical source/body documents are deduplicated; different sources are retained.
    """
    code = _code(product_code)
    if not code or type(max_tokens) is not int or max_tokens < 1:
        raise ValueError("A product code and a positive token budget are required.")
    if type(max_metadata_bytes) is not int or max_metadata_bytes < 1:
        raise ValueError("A positive metadata byte budget is required.")
    easy = list(_matching(easy_rows, code, "itemSeq"))
    dur = list(_matching(dur_product_rows, code, "ITEM_SEQ"))
    permits = list(_matching(permit_rows, code, "ITEM_SEQ"))
    interactions = list(_matching(interaction_rows, code, "ITEM_SEQ"))
    names = [public_text(row.get(field)) for rows, field in (
        (easy, "itemName"), (permits, "ITEM_NAME"), (dur, "ITEM_NAME"),
        (interactions, "ITEM_NAME")) for row in rows]
    fallback_name = min((name for name in names if name), default="")
    documents = set()
    rendered = []

    def fits(text, name, kind, source):
        count = tokenizer.count(text)
        if type(count) is not int or count < 0:
            raise ValueError("Tokenizer returned an invalid token count.")
        metadata = _metadata(code, name, kind, source, text)
        return count <= max_tokens and len(json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")) <= max_metadata_bytes

    def document(name, kind, body, source):
        if body:
            if not name:
                raise ValueError("Public document has no exact product name.")
            documents.add((name, kind, source, body))

    for row in easy:
        name = public_text(row.get("itemName")) or fallback_name
        for kind, field in (("efficacy", "efcyQesitm"), ("usage", "useMethodQesitm")):
            document(name, kind, public_text(row.get(field)), EASY_SOURCE)
        warnings = [f"{label}:\n{text}" for field, label in WARNING_FIELDS
                    if (text := public_text(row.get(field)))]
        document(name, "warnings", "\n\n".join(warnings), EASY_SOURCE)
    for rows, source in ((permits, PERMIT_SOURCE), (dur, DUR_SOURCE)):
        for row in rows:
            name = public_text(row.get("ITEM_NAME")) or fallback_name
            for kind, field in (("efficacy", "EE_DOC_DATA"), ("usage", "UD_DOC_DATA"),
                                ("warnings", "NB_DOC_DATA")):
                document(name, kind, _permit_text(row.get(field)), source)

    for name, kind, source, body in sorted(documents):
        prefix = _header(code, name, kind)
        pieces = _split_to_fit(body, lambda piece: fits(prefix + piece, name, kind, source))
        if "".join(pieces) != body:
            raise ValueError("Public document splitting lost source text.")
        rendered.extend((name, kind, source, prefix + piece) for piece in pieces)

    groups = defaultdict(list)
    before = Counter()
    for row in interactions:
        name = public_text(row.get("ITEM_NAME")) or fallback_name
        reason = public_text(row.get("PROHBT_CONTENT"))
        other_name = public_text(row.get("MIXTURE_ITEM_NAME"))
        other_ingredient = public_text(row.get("MIXTURE_INGR_KOR_NAME"))
        # No reason or no associated counterpart cannot ground a contraindication.
        if not reason or not (other_name or other_ingredient):
            continue
        if not name:
            raise ValueError("Public interaction has no exact product name.")
        ingredient = public_text(row.get("INGR_KOR_NAME"))
        other_code = _code(row.get("MIXTURE_ITEM_SEQ"))
        key = (code, name, ingredient, other_ingredient, reason, INTERACTION_SOURCE)
        counterpart = (other_code, other_name)
        groups[key].append(counterpart)
        before[(key, counterpart)] += 1

    after = Counter()
    for key, counterparts in sorted(groups.items()):
        _, name, ingredient, other_ingredient, reason, source = key
        prefix = (_header(code, name, "interaction") + f"대상 약 성분: {ingredient}\n"
                  f"상대 약 성분: {other_ingredient}\n금기 사유:\n")
        suffix = "\n상대 품목 목록:\n"
        rows = sorted(counterparts)
        lines = [f"- 품목코드: {other_code} | 약품명: {other_name}"
                 for other_code, other_name in rows]
        unique_lines = sorted(set(lines))
        if all(fits(prefix + reason + suffix + line, name, "interaction", source)
               for line in unique_lines):
            parts = [reason]
        else:
            # Reserve a fixed-width marker, so the final part number has equal size.
            marker = "금기 사유 분할: 999999/999999\n"
            parts = _split_to_fit(reason, lambda part: all(
                fits(prefix + marker + part + suffix + line, name, "interaction", source)
                for line in unique_lines))
            if len(parts) > 999999 or "".join(parts) != reason:
                raise ValueError("Invalid public interaction reason split.")
        for index, part in enumerate(parts, 1):
            marker = "" if len(parts) == 1 else f"금기 사유 분할: {index:06d}/{len(parts):06d}\n"
            start = prefix + marker + part + suffix
            packed = []
            part_counter = Counter()

            def flush():
                text = start + "\n".join(packed)
                if not fits(text, name, "interaction", source):
                    raise ValueError("Public interaction exceeded the chunk budget.")
                rendered.append((name, "interaction", source, text))

            for counterpart, line in zip(rows, lines):
                candidate = start + "\n".join(packed + [line])
                if packed and not fits(candidate, name, "interaction", source):
                    flush()
                    packed = []
                packed.append(line)
                part_counter[(key, counterpart)] += 1
            if packed:
                flush()
            expected = Counter({(key, counterpart): multiplicity
                                for counterpart, multiplicity in Counter(rows).items()})
            if part_counter != expected:
                raise ValueError("Public interaction grouping lost a relationship.")
        # Reason parts repeat the counterpart list; logical relationships count once.
        after.update(expected)
    if before != after:
        raise ValueError("Public interaction grouping lost a relationship.")

    config = {"chunker": CHUNKER_VERSION, "max_tokens": max_tokens,
              "max_metadata_bytes": max_metadata_bytes}
    duplicates = Counter()
    chunks = []
    for name, kind, source, text in rendered:
        metadata = _metadata(code, name, kind, source, text)
        digest = hashlib.sha256(json.dumps(
            {"config": config, "metadata": metadata}, ensure_ascii=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        duplicates[digest] += 1
        occurrence = duplicates[digest]
        record_id = f"{code}-{kind}-{digest}"
        if occurrence > 1:
            record_id += f"-{occurrence}"
        chunks.append({"id": record_id, "text": text, "metadata": metadata})
    return chunks
