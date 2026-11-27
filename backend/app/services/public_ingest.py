"""Strict page reader for the approved public medication APIs.

This module only reads one page. The full-ingest runner owns retries, source
snapshots, deduplication, checkpoints, and completeness checks across pages.
"""

import re
import xml.etree.ElementTree as ET

import httpx

from app import config
from app.services.public_api import DUR_URL, EASY_URL, PERMIT_URL


# Public Data Portal API definitions:
# https://www.data.go.kr/data/15075057/openapi.do (e약은요)
# https://www.data.go.kr/data/15059486/openapi.do (DUR)
# https://www.data.go.kr/data/15095677/openapi.do (제품 허가 상세)
SOURCE_SPECS = {
    "easy": {
        "url": f"{EASY_URL}/getDrbEasyDrugList",
        "format": "json",
        "code_field": "itemSeq",
    },
    "dur_products": {
        "url": f"{DUR_URL}/getDurPrdlstInfoList03",
        "format": "xml",
        "code_field": "ITEM_SEQ",
    },
    "permit": {
        "url": f"{PERMIT_URL}/getDrugPrdtPrmsnDtlInq08",
        "format": "json",
        "code_field": "ITEM_SEQ",
    },
    "interactions": {
        "url": f"{DUR_URL}/getUsjntTabooInfoList03",
        "format": "xml",
        "code_field": "ITEM_SEQ",
    },
}


class PublicIngestError(Exception):
    """Safe-to-log source failure; never contains request URLs or response bodies."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 retry_after: float | None = None, fatal: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.fatal = fatal


def _retry_after(value: str | None) -> float | None:
    # Do not pass arbitrary provider headers to logs or retry calculations.
    if not value or not re.fullmatch(r"\d{1,5}(?:\.\d{1,3})?", value):
        return None
    seconds = float(value)
    return seconds if seconds <= 3600 else None


def _integer(value: object, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal() and value.isascii():
        return int(value)
    raise PublicIngestError(f"Invalid public pagination field: {field}.")


def _items_json(body: dict) -> list[dict]:
    items = body.get("items")
    if isinstance(items, dict) and "item" in items:
        items = items["item"]
    if items is None or items == {}:
        return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise PublicIngestError("Invalid public JSON items.")
    return items


def _check_result_code(header: dict) -> None:
    result_code = str(header.get("resultCode", "")).strip()
    if result_code in ("20", "22"):
        # Rejections may contain only a header, without pagination/body data.
        raise PublicIngestError("Public API access denied or request quota exceeded.", fatal=True)
    if result_code != "00":
        raise PublicIngestError("Public API returned an unsuccessful result code.")


def _parse_json(response: httpx.Response) -> tuple[dict, dict, list[dict]]:
    try:
        payload = response.json()
    except ValueError:
        raise PublicIngestError("Invalid public JSON response.") from None
    if not isinstance(payload, dict):
        raise PublicIngestError("Invalid public JSON envelope.")
    envelope = payload.get("response", payload)
    if not isinstance(envelope, dict):
        raise PublicIngestError("Invalid public JSON envelope.")
    header = envelope.get("header")
    if not isinstance(header, dict):
        raise PublicIngestError("Missing public JSON header or body.")
    _check_result_code(header)
    body = envelope.get("body")
    if not isinstance(body, dict):
        raise PublicIngestError("Missing public JSON header or body.")
    return header, body, _items_json(body)


def _parse_xml(response: httpx.Response) -> tuple[dict, dict, list[dict]]:
    # DUR normally returns XML; reject DTDs and malformed or unexpected roots.
    if b"<!DOCTYPE" in response.content.upper():
        raise PublicIngestError("Invalid public XML response.")
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError:
        raise PublicIngestError("Invalid public XML response.") from None
    if root.tag != "response":
        raise PublicIngestError("Invalid public XML envelope.")
    header_element = root.find("header")
    if header_element is None:
        raise PublicIngestError("Missing public XML header or body.")
    header = {child.tag: child.text for child in header_element}
    _check_result_code(header)
    body_element = root.find("body")
    if body_element is None:
        raise PublicIngestError("Missing public XML header or body.")
    body = {child.tag: child.text for child in body_element if child.tag != "items"}
    items_element = body_element.find("items")
    rows = []
    if items_element is not None:
        for item in items_element:
            if item.tag != "item":
                raise PublicIngestError("Invalid public XML items.")
            row = {}
            for field in item:
                if field.tag in row:
                    raise PublicIngestError("Duplicate public XML item field.")
                row[field.tag] = field.text
            rows.append(row)
    return header, body, rows


async def fetch_page(client: httpx.AsyncClient, source: str, page: int,
                     size: int = 100) -> dict:
    """Read and validate one unfiltered source page without hiding failures.

    A zero-item page is valid only when totalCount proves that page is past the
    end. Cross-page total stability and unique-code coverage are runner duties.
    """
    if not isinstance(source, str) or source not in SOURCE_SPECS:
        raise ValueError("Unknown public medication source.")
    if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 100:
        raise ValueError("page must be positive and size must be between 1 and 100.")
    if not config.SERVICE_KEY.strip():
        raise PublicIngestError("Public API service key is not configured.")

    spec = SOURCE_SPECS[source]
    try:
        response = await client.get(spec["url"], params={
            "serviceKey": config.SERVICE_KEY,
            "pageNo": page,
            "numOfRows": size,
            "type": spec["format"],
        }, timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        raise PublicIngestError("Public API transport error.") from None
    if response.status_code != 200:
        raise PublicIngestError(
            "Public API HTTP error.", status_code=response.status_code,
            retry_after=_retry_after(response.headers.get("Retry-After")),
        )

    _, body, items = (
        _parse_json(response) if spec["format"] == "json" else _parse_xml(response)
    )
    total = _integer(body.get("totalCount"), "totalCount")
    returned_page = _integer(body.get("pageNo"), "pageNo")
    returned_size = _integer(body.get("numOfRows"), "numOfRows")
    if returned_page != page or returned_size != size:
        raise PublicIngestError("Public API pagination differs from request.")
    expected = min(size, max(0, total - (page - 1) * size))
    if len(items) != expected:
        raise PublicIngestError("Public API page item count is incomplete.")
    return {"total": total, "page": page, "size": size, "items": items}
