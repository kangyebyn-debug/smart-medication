"""Retrieve public drug documents only after product identities are confirmed.

The query embedding contains an official product name and a fixed information
type, never the user's free-form question. Pinecone filters and local checks are
both required: a nearest neighbour alone is not a drug identity check.
"""

import json
import math
import os
import re

import httpx
from fastapi import HTTPException

from app import config  # Load backend/.env before reading the Voyage key.
from app.services.pinecone_full import DIMENSION, NAMESPACE, PineconeFull, PineconeFullError
from app.services.pinecone_pilot import _host_url
from app.services.voyage_dataset import (
    DUR_SOURCE, EASY_SOURCE, INTERACTION_SOURCE, PERMIT_SOURCE,
)
from app.services.voyage_embeddings import MODEL, URL, VoyageError, _vectors


ALLOWED_SOURCES = frozenset({EASY_SOURCE, DUR_SOURCE, PERMIT_SOURCE, INTERACTION_SOURCE})
CHUNK_TYPES = ("효능효과", "용법용량", "주의사항", "병용금기")
MAX_PRODUCTS = 4
QUERY_TOP_K = 8
MAX_CHUNKS = 4
_COUNTERPART = re.compile(r"- 품목코드: ([^\s|]*) \| 약품명: (.*)")


def _bad_evidence() -> HTTPException:
    return HTTPException(status_code=502, detail="공공 의약품 검색 근거를 확인할 수 없습니다.")


def _provider_error(status: int | None, service: str) -> HTTPException:
    if status == 429:
        return HTTPException(status_code=429, detail=f"{service} 요청 한도를 초과했습니다. 잠시 후 다시 시도해주세요.")
    if status in (401, 402, 403):
        return HTTPException(status_code=503, detail=f"{service} 설정을 확인할 수 없습니다.")
    return HTTPException(status_code=502, detail=f"{service} 요청에 실패했습니다.")


def _products(products: object) -> list[dict]:
    if not isinstance(products, list) or not 1 <= len(products) <= MAX_PRODUCTS:
        raise ValueError("확인된 약품은 1~4개여야 합니다.")
    checked = []
    seen = set()
    for item in products:
        if not isinstance(item, dict):
            raise ValueError("확인된 약품 형식이 올바르지 않습니다.")
        code, name = item.get("product_code"), item.get("drug_name")
        if (not isinstance(code, str) or not re.fullmatch(r"[0-9]+", code)
                or not isinstance(name, str) or not name.strip() or name != name.strip()
                or "\n" in name or code in seen):
            raise ValueError("확인된 품목코드 또는 제품명이 올바르지 않습니다.")
        seen.add(code)
        checked.append({"product_code": code, "drug_name": name})
    return checked


def _types_for(question: str, product_count: int) -> tuple[str, ...]:
    # Deliberately narrow keyword routing; no LLM or vector search identifies a drug.
    if (re.search(r"같이|함께|병용|상호.?작용|조합|동시에|섞어|[와과랑] 먹", question)
            or (product_count >= 2 and re.search(r"먹어도|복용해도", question))):
        return ("병용금기",)
    requested = []
    if re.search(r"효능|효과|무슨 약|어디에|왜 먹|치료", question):
        requested.append("효능효과")
    if re.search(r"용법|용량|몇 번|몇 알|언제|어떻게|식전|식후|복용법", question):
        requested.append("용법용량")
    if re.search(r"주의|부작용|이상반응|경고|조심|안전|먹어도|복용해도", question):
        requested.append("주의사항")
    return tuple(requested or CHUNK_TYPES[:3])


async def _embed_queries(texts: list[str]) -> list[list[float]]:
    key = os.getenv("VOYAGE_API_KEY", "").strip()
    if not key:
        raise _provider_error(401, "의약품 검색")
    body = {
        "input": texts, "model": MODEL, "input_type": "query",
        "truncation": False, "output_dimension": DIMENSION, "output_dtype": "float",
    }
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(
                URL, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                json=body,
            )
    except httpx.HTTPError:
        raise _provider_error(None, "의약품 검색") from None
    if response.is_error:
        raise _provider_error(response.status_code, "의약품 검색")
    try:
        return _vectors(response.json(), len(texts))["vectors"]
    except (ValueError, VoyageError):
        raise _bad_evidence() from None


def _filter_interaction(text: str, other_products: dict[str, str]) -> str | None:
    before, separator, rows = text.partition("\n상대 품목 목록:\n")
    if (not separator or "\n상대 품목 목록:\n" in rows
            or before.count("금기 사유:\n") != 1
            or not before.split("금기 사유:\n", 1)[1].strip() or not rows):
        raise _bad_evidence()
    selected = []
    for line in rows.split("\n"):
        match = _COUNTERPART.fullmatch(line)
        if match is None:
            raise _bad_evidence()
        code, name = match.groups()
        if code in other_products:
            if name != other_products[code]:
                raise _bad_evidence()
            if line not in selected:
                selected.append(line)
    if not selected:
        return None
    reason = before.split("금기 사유:\n", 1)[1]
    # Ingest may split one contraindication reason across several vectors.
    # A single retrieved part cannot ground the complete reason, so never
    # expose it as if it were the whole public DUR result.
    if reason.startswith("금기 사유 분할:"):
        if not re.match(r"금기 사유 분할: [0-9]{6}/[0-9]{6}\n", reason):
            raise _bad_evidence()
        return None
    # Other counterpart rows never enter the Gemini request.
    return before + separator + "\n".join(selected)


def _checked_match(match: object, product: dict, kind: str, others: dict[str, str]) -> dict | None:
    if not isinstance(match, dict):
        raise _bad_evidence()
    record_id, score, metadata = match.get("id"), match.get("score"), match.get("metadata")
    if (not isinstance(record_id, str) or not record_id.strip()
            or type(score) not in (int, float) or not math.isfinite(score)
            or not isinstance(metadata, dict)
            or set(metadata) != {"product_code", "drug_name", "chunk_type", "text", "source"}):
        raise _bad_evidence()
    code, name = product["product_code"], product["drug_name"]
    if (metadata["product_code"] != code or metadata["drug_name"] != name
            or metadata["chunk_type"] != kind or metadata["source"] not in ALLOWED_SOURCES
            or any(not isinstance(value, str) for value in metadata.values())
            or not isinstance(metadata["text"], str) or not metadata["text"].strip()
            or (kind == "병용금기") != (metadata["source"] == INTERACTION_SOURCE)):
        raise _bad_evidence()
    if len(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 38_000:
        raise _bad_evidence()
    text = metadata["text"]
    header = f"약품명: {name}\n품목코드: {code}\n정보 유형: {kind}\n"
    if not text.startswith(header) or not text[len(header):].strip():
        raise _bad_evidence()
    if kind == "병용금기":
        text = _filter_interaction(text, others)
        if text is None:
            return None
    return {
        "evidence_id": record_id, "product_code": code, "drug_name": name,
        "chunk_type": kind, "text": text, "source": metadata["source"],
        "_score": float(score),
    }


def _select_chunks(candidates: list[dict], products: list[dict]) -> list[dict]:
    # Prefer one relevant document per confirmed product before filling the
    # remaining places by score. This avoids a common long-document product
    # crowding every other confirmed medicine out of the four-chunk budget.
    ordered = sorted(candidates, key=lambda row: -row["_score"])
    selected = []
    used_ids = set()
    for product in products:
        first = next((row for row in ordered if row["product_code"] == product["product_code"]
                      and row["evidence_id"] not in used_ids), None)
        if first is not None:
            selected.append(first)
            used_ids.add(first["evidence_id"])
    for row in ordered:
        if len(selected) >= MAX_CHUNKS:
            break
        if row["evidence_id"] not in used_ids:
            selected.append(row)
            used_ids.add(row["evidence_id"])
    for row in selected:
        del row["_score"]
    return selected


async def collect_rag_evidence(question: str, products: list[dict]) -> dict:
    """Return only source-verified chunks for 1–4 confirmed product codes."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("질문이 비어 있습니다.")
    confirmed = _products(products)
    kinds = _types_for(question, len(confirmed))
    scope = (
        "확인된 품목코드 " + ", ".join(item["product_code"] for item in confirmed)
        + "의 식약처 공공 의약품 문서에서 " + ", ".join(kinds)
        + "를 코드·유형별 상위 최대 8개씩 조회하고, 검증된 청크 최대 4개만 답변 근거로 사용합니다. "
        "전체 DUR 자료를 망라한 결과가 아닙니다. "
        "근거 미발견은 안전하거나 함께 복용해도 된다는 뜻이 아닙니다."
    )
    if kinds == ("병용금기",) and len(confirmed) < 2:
        return {"products": confirmed, "chunks": [], "scope": scope + " 비교 상대 약품은 확인되지 않았습니다."}

    plans = [(product, kind) for product in confirmed for kind in kinds
             if kind != "병용금기" or len(confirmed) >= 2]
    if not plans:
        return {"products": confirmed, "chunks": [], "scope": scope}
    vectors = await _embed_queries([f"공식 의약품 {product['drug_name']}의 {kind} 정보" for product, kind in plans])
    candidates = []
    seen_ids = set()
    try:
        async with PineconeFull() as pinecone:
            description = await pinecone.describe_index()  # Never ensure/create an index here.
            if not description["status"]["ready"]:
                raise HTTPException(status_code=503, detail="의약품 검색 인덱스를 사용할 수 없습니다.")
            host = _host_url(description["host"])
            for (product, kind), vector in zip(plans, vectors):
                # Pinecone official 2026-04 data-plane OpenAPI: POST /query with
                # namespace, vector, topK, includeMetadata and metadata filter.
                # https://raw.githubusercontent.com/pinecone-io/pinecone-api/refs/heads/main/2026-04/db_data_2026-04.oas.yaml
                body = json.dumps({
                    "namespace": NAMESPACE, "vector": vector, "topK": QUERY_TOP_K,
                    "includeMetadata": True,
                    "filter": {"$and": [
                        {"product_code": {"$eq": product["product_code"]}},
                        {"chunk_type": {"$eq": kind}},
                    ]},
                }, ensure_ascii=False, allow_nan=False).encode("utf-8")
                payload = await pinecone._request("POST", f"{host}/query", body=body)
                if payload.get("namespace", NAMESPACE) != NAMESPACE:
                    raise _bad_evidence()
                matches = payload.get("matches")
                if not isinstance(matches, list) or len(matches) > QUERY_TOP_K:
                    raise _bad_evidence()
                others = {item["product_code"]: item["drug_name"] for item in confirmed
                          if item["product_code"] != product["product_code"]}
                for match in matches:
                    if not isinstance(match, dict) or match.get("id") in seen_ids:
                        raise _bad_evidence()
                    seen_ids.add(match.get("id"))
                    checked = _checked_match(match, product, kind, others)
                    if checked is not None:
                        candidates.append(checked)
    except PineconeFullError as exc:
        if exc.fatal and exc.status_code is None:
            raise HTTPException(status_code=503, detail="의약품 검색 설정을 확인할 수 없습니다.") from None
        raise _provider_error(exc.status_code, "의약품 검색") from None
    except HTTPException:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeError):
        raise _bad_evidence() from None

    chunks = _select_chunks(candidates, confirmed)
    return {"products": confirmed, "chunks": chunks, "scope": scope}
