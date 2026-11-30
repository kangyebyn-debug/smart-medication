"""Public-only pilot documents; no saved medicines, profiles or chat history are read."""

from html.parser import HTMLParser
import re

from app.services.public_api import (
    DURResponseError,
    DUR_URL,
    EASY_URL,
    get_easy_drug_page,
    get_interactions_by_item_name,
)


MAX_CHUNK_CHARACTERS = 1000
EASY_SOURCE = f"{EASY_URL}/getDrbEasyDrugList"
INTERACTION_SOURCE = f"{DUR_URL}/getUsjntTabooInfoList03"
CHUNK_TYPES = {
    "efficacy": "효능효과",
    "usage": "용법용량",
    "warnings": "주의사항",
    "interaction": "병용금기",
}
WARNING_FIELDS = (
    ("atpnWarnQesitm", "복용 전 경고"),
    ("atpnQesitm", "복용 시 주의사항"),
    ("intrcQesitm", "상호작용 관련 주의사항 (e약은요)"),
    ("seQesitm", "이상반응"),
    ("depositMethodQesitm", "보관 방법"),
)


class _PublicTextParser(HTMLParser):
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


def _text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DURResponseError("Invalid public drug text")
    parser = _PublicTextParser()
    parser.feed(value)
    parser.close()
    return "\n".join(
        line for part in "".join(parser.parts).splitlines()
        if (line := re.sub(r"\s+", " ", part).strip())
    )


def _identity(product: dict) -> tuple[str, str]:
    code = product.get("itemSeq")
    if isinstance(code, bool) or not isinstance(code, (str, int)) or not str(code).strip():
        raise DURResponseError("Missing public drug product code")
    name = _text(product.get("itemName"))
    if not name:
        raise DURResponseError("Missing public drug name")
    return str(code).strip(), name


def _chunks(code: str, name: str, kind: str, document: str, source: str,
            *, start: int = 1, context: str = "") -> list[dict]:
    if not document.strip():
        return []
    prefix = f"약품명: {name}\n품목코드: {code}\n정보 유형: {CHUNK_TYPES[kind]}\n{context}"
    available = MAX_CHUNK_CHARACTERS - len(prefix)
    if available < 1:
        raise DURResponseError("Public drug identity exceeds chunk size")
    chunks = []
    remaining = document.strip()
    while remaining:
        end = min(available, len(remaining))
        if len(remaining) > available:
            # Prefer a paragraph/sentence boundary; never omit the remaining source text.
            boundary = max(remaining.rfind("\n", 0, end), remaining.rfind(". ", 0, end))
            if boundary >= available // 2:
                end = boundary + 1
        text = prefix + remaining[:end].strip()
        chunks.append({
            "id": f"{code}-{kind}-{start + len(chunks)}",
            "text": text,
            "metadata": {
                "product_code": code,
                "drug_name": name,
                "chunk_type": CHUNK_TYPES[kind],
                "text": text,
                "source": source,
            },
        })
        remaining = remaining[end:].strip()
    return chunks


async def collect_pilot_products(limit: int = 1000) -> list[dict]:
    """Collect distinct public e약은요 products, at most 1000 for this pilot."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("pilot limit must be between 1 and 1000")
    products, seen = [], set()
    page = 1
    while len(products) < limit:
        rows = await get_easy_drug_page(page, size=100)
        if not rows:
            break
        new_codes = 0
        for row in rows:
            code, _ = _identity(row)
            if code in seen:
                continue
            seen.add(code)
            products.append(row)
            new_codes += 1
            if len(products) == limit:
                break
        if not new_codes:
            raise DURResponseError("Repeated public drug page")
        if len(rows) < 100:
            break
        page += 1
    return products


def build_public_chunks(product: dict) -> list[dict]:
    """Build e약은요 text only; this function makes no DUR request or safety claim."""
    code, name = _identity(product)
    chunks = []
    for kind, field in (("efficacy", "efcyQesitm"), ("usage", "useMethodQesitm")):
        chunks.extend(_chunks(code, name, kind, _text(product.get(field)), EASY_SOURCE))
    warnings = []
    for field, label in WARNING_FIELDS:
        value = _text(product.get(field))
        if value:
            warnings.append(f"{label}:\n{value}")
    chunks.extend(_chunks(code, name, "warnings", "\n\n".join(warnings), EASY_SOURCE))
    return chunks


async def build_product_chunks(product: dict) -> list[dict]:
    """Keep official text and exact-code DUR evidence; empty DUR is not a safety claim.

    The caller owns concurrency/retries. Source failures propagate, so a partial
    product cannot silently be treated as a successfully collected document.
    """
    code, name = _identity(product)
    chunks = build_public_chunks(product)

    interactions = []
    seen_pages = set()
    page = 1
    while True:
        rows = await get_interactions_by_item_name(name, page=page, size=100)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise DURResponseError("Invalid public DUR items")
        # The name endpoint is a partial-name search: another product's evidence
        # must not be attached to this product, even if its name looks identical.
        signature = repr(rows)
        if rows and signature in seen_pages:
            raise DURResponseError("Repeated public DUR page")
        seen_pages.add(signature)
        interactions.extend(row for row in rows if str(row.get("ITEM_SEQ", "")) == code)
        if len(rows) < 100:
            break
        page += 1

    part = 1
    # Stable ordering keeps product-code/type/part ids repeatable on reruns.
    for row in sorted(interactions, key=lambda item: tuple(str(item.get(key) or "") for key in (
        "MIXTURE_ITEM_SEQ", "MIXTURE_ITEM_NAME", "INGR_KOR_NAME",
        "MIXTURE_INGR_KOR_NAME", "PROHBT_CONTENT",
    ))):
        reason = _text(row.get("PROHBT_CONTENT"))
        if not reason:
            continue
        details = []
        for field, label in (
            ("MIXTURE_ITEM_SEQ", "상대 품목코드"),
            ("MIXTURE_ITEM_NAME", "상대 약품명"),
            ("INGR_KOR_NAME", "대상 약 성분"),
            ("MIXTURE_INGR_KOR_NAME", "상대 약 성분"),
        ):
            value = row.get(field)
            if field == "MIXTURE_ITEM_SEQ" and type(value) is int:
                value = str(value)
            value = _text(value)
            if value:
                details.append(f"{label}: {value}")
        # An unassociated reason is not enough to ground a particular combination.
        if not _text(row.get("MIXTURE_ITEM_NAME")) and not _text(row.get("MIXTURE_INGR_KOR_NAME")):
            continue
        context = "\n".join(details) + "\n금기 사유:\n"
        documents = _chunks(code, name, "interaction", reason, INTERACTION_SOURCE,
                            start=part, context=context)
        chunks.extend(documents)
        part += len(documents)
    return chunks
