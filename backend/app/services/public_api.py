import httpx
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from app.config import SERVICE_KEY

DUR_URL  = "https://apis.data.go.kr/1471000/DURPrdlstInfoService03"
EASY_URL = "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService"
PERMIT_URL = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08"


class DURResponseError(Exception):
    """DUR API returned a response that cannot be used as valid drug data."""


class _PlainTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")


def permit_document_text(document: object) -> str:
    """Extract readable paragraphs from an official permit document."""
    if not isinstance(document, str) or not document.strip():
        return ""

    source = document.strip()
    if not source.startswith("<"):
        return source
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        return ""
    if root.tag != "DOC":
        return ""

    paragraphs = root.findall(".//PARAGRAPH") or [root]
    lines = []
    for paragraph in paragraphs:
        parser = _PlainTextParser()
        parser.feed("".join(paragraph.itertext()))
        parser.close()
        line = "".join(parser.parts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _parse_xml_items(xml_text: str) -> list:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise DURResponseError("Invalid DUR XML") from exc
    if root.findtext(".//resultCode", "") != "00":
        raise DURResponseError("Unsuccessful DUR response")
    items = root.find(".//items")
    if items is None:
        return []
    return [{child.tag: child.text for child in item} for item in items.findall("item")]


async def _dur_get(endpoint: str, name: str, page: int = 1, size: int = 20) -> list:
    params = {
        "serviceKey": SERVICE_KEY,
        "pageNo": page,
        "numOfRows": size,
        "itemName": name,
    }
    async with httpx.AsyncClient() as client:
        resp = await client.get(f"{DUR_URL}/{endpoint}", params=params, timeout=15)
        resp.raise_for_status()
    return _parse_xml_items(resp.text)


async def search_drug_by_name(name: str, page: int = 1, size: int = 10) -> list:
    return await _dur_get("getDurPrdlstInfoList03", name, page, size)


async def get_interactions_by_item_name(name: str, page: int = 1, size: int = 20) -> list:
    return await _dur_get("getUsjntTabooInfoList03", name, page, size)


async def get_pregnancy_warnings(name: str, page: int = 1, size: int = 20) -> list:
    return await _dur_get("getPwnmTabooInfoList03", name, page, size)


async def get_elderly_warnings(name: str, page: int = 1, size: int = 20) -> list:
    return await _dur_get("getOdsnTabooInfoList03", name, page, size)


async def get_age_warnings(name: str, page: int = 1, size: int = 20) -> list:
    return await _dur_get("getSpcifyAgrdeTabooInfoList03", name, page, size)


async def get_easy_drug_info(name: str, item_seq: str | None = None) -> dict:
    """e약은요 API에서 품목번호 또는 정확한 이름으로 상세정보를 찾는다."""
    params = {
        "serviceKey": SERVICE_KEY,
        "type": "json",
        "numOfRows": 100,
    }
    if item_seq is not None:
        params["itemSeq"] = item_seq
    else:
        params["itemName"] = name
    try:
        async with httpx.AsyncClient() as client:
            page = 1
            while True:
                params["pageNo"] = page
                resp = await client.get(f"{EASY_URL}/getDrbEasyDrugList", params=params, timeout=10)
                resp.raise_for_status()
                data = resp.json()
                body = data.get("body") or data.get("response", {}).get("body", {})
                if not isinstance(body, dict):
                    return {}

                items = body.get("items") or []
                if isinstance(items, dict):
                    items = items.get("item", items)
                if isinstance(items, dict):
                    items = [items]
                if not isinstance(items, list) or not items:
                    return {}

                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item_seq is not None:
                        if str(item.get("itemSeq", "")) == item_seq:
                            return item
                    elif (item.get("itemName") or "").strip() == name.strip():
                        return item

                total_count = int(body.get("totalCount", 0))
                rows_per_page = int(body.get("numOfRows", params["numOfRows"]))
                if rows_per_page < 1 or page * rows_per_page >= total_count:
                    return {}
                page += 1
    except Exception:
        pass
    return {}


async def get_easy_drug_page(page: int, size: int = 100) -> list[dict]:
    """파일럿용 공개 e약은요 한 페이지를 조회하며 오류를 빈 결과로 바꾸지 않는다."""
    if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 100:
        raise ValueError("page must be positive and size must be between 1 and 100")
    params = {
        "serviceKey": SERVICE_KEY,
        "type": "json",
        "pageNo": page,
        "numOfRows": size,
    }
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{EASY_URL}/getDrbEasyDrugList", params=params, timeout=15)
        response.raise_for_status()
    try:
        payload = response.json()
        if not isinstance(payload, dict):
            raise DURResponseError("Invalid easy drug response")
        envelope = payload.get("response", payload)
        if not isinstance(envelope, dict):
            raise DURResponseError("Invalid easy drug envelope")
        header, body = envelope.get("header"), envelope.get("body")
        if not isinstance(header, dict) or str(header.get("resultCode")) != "00":
            raise DURResponseError("Unsuccessful easy drug response")
        if not isinstance(body, dict):
            raise DURResponseError("Missing easy drug body")
        total = body.get("totalCount")
        rows = body.get("numOfRows")
        returned_page = body.get("pageNo")
        if any(type(value) not in (int, str) or not str(value).isdigit()
               for value in (total, rows, returned_page)):
            raise DURResponseError("Invalid easy drug pagination")
        if int(total) < 0 or int(rows) != size or int(returned_page) != page:
            raise DURResponseError("Unexpected easy drug pagination")
        items = body.get("items")
        if isinstance(items, dict) and "item" in items:
            items = items["item"]
        if isinstance(items, dict):
            items = [items]
        expected = min(size, max(0, int(total) - (page - 1) * size))
        if items is None and expected == 0:
            items = []
        if not isinstance(items, list) or len(items) != expected:
            raise DURResponseError("Invalid easy drug items")
        if any(not isinstance(item, dict) for item in items):
            raise DURResponseError("Invalid easy drug item")
        return items
    except (ValueError, TypeError, KeyError) as exc:
        raise DURResponseError("Invalid easy drug JSON or pagination") from exc


async def get_permit_drug_info(item_seq: str) -> dict:
    """Fetch the official product permit only when its product code matches."""
    params = {
        "serviceKey": SERVICE_KEY,
        "item_seq": item_seq,
        "type": "json",
        "pageNo": 1,
        "numOfRows": 100,
    }
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{PERMIT_URL}/getDrugPrdtPrmsnDtlInq08", params=params, timeout=15)
            resp.raise_for_status()
        data = resp.json()
        header = data.get("header") or data.get("response", {}).get("header", {})
        if not isinstance(header, dict) or str(header.get("resultCode")) != "00":
            return {}
        body = data.get("body") or data.get("response", {}).get("body", {})
        if not isinstance(body, dict):
            return {}
        items = body.get("items") or []
        if isinstance(items, dict):
            items = items.get("item", items)
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return {}
        for item in items:
            if isinstance(item, dict) and str(item.get("ITEM_SEQ", "")) == item_seq:
                return item
    except Exception:
        pass
    return {}
