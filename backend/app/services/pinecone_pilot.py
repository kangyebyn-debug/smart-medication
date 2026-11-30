"""Bounded REST client for the public-drug pilot, not an application RAG path."""

import asyncio
import json
import math
import re
from urllib.parse import urlsplit

import httpx

from app.config import PINECONE_API_KEY


INDEX_NAME = "smart-medication-drugs-pilot"
DIMENSION = 768
METRIC = "cosine"
CLOUD = "aws"
REGION = "us-east-1"
NAMESPACE = "public-drugs-pilot"
CONTROL_URL = "https://api.pinecone.io"
# 2026-11-27 공식 문서 확인: Starter는 AWS us-east-1만 지원한다.
# https://docs.pinecone.io/guides/indexes/index-configuration#cloud-regions
# 2026-07의 schema-only 생성 API와 혼용하지 않고, 공식 legacy vector guide가
# 안내하는 2026-04 REST 계약으로 외부 임베딩 벡터를 저장한다(새 SDK 불필요).
# https://docs.pinecone.io/guides/legacy/vectors-api/create-a-vector-index
API_VERSION = "2026-04"
METADATA_KEYS = {"product_code", "drug_name", "chunk_type", "text", "source"}
REQUIRED_METADATA_KEYS = {"product_code", "drug_name", "chunk_type", "text"}
CHUNK_TYPES = {"효능효과", "용법용량", "주의사항", "병용금기"}


class PineconePilotError(Exception):
    """Safe diagnostic fields; provider response bodies and credentials are omitted."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 retry_after: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _host_url(host: object) -> str:
    if not isinstance(host, str) or not host or re.search(r"\s", host):
        raise PineconePilotError("Pinecone index host is invalid.")
    value = host if "://" in host else f"https://{host}"
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
        valid = (
            parsed.scheme == "https" and parsed.username is None
            and parsed.password is None and parsed.port is None
            and parsed.path in ("", "/") and not parsed.query and not parsed.fragment
            and hostname.endswith(".pinecone.io") and ".svc." in hostname
            and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", hostname)
        )
    except ValueError:
        valid = False
    if not valid:
        raise PineconePilotError("Pinecone index host is invalid.")
    return f"https://{hostname}"


def _validate_description(payload: dict) -> None:
    spec = payload.get("spec")
    serverless = spec.get("serverless") if isinstance(spec, dict) else None
    if not isinstance(serverless, dict):
        raise PineconePilotError("Existing pilot index configuration does not match.")
    capacity = serverless.get("read_capacity", {"mode": "OnDemand"})
    if (
        payload.get("name") != INDEX_NAME or payload.get("dimension") != DIMENSION
        or payload.get("metric") != METRIC or payload.get("vector_type") != "dense"
        or serverless.get("cloud") != CLOUD or serverless.get("region") != REGION
        or not isinstance(capacity, dict) or capacity.get("mode") != "OnDemand"
        or payload.get("embed") is not None
    ):
        # Never reconfigure, recreate, delete, or silently use a different index.
        raise PineconePilotError("Existing pilot index configuration does not match.")
    status = payload.get("status")
    if not isinstance(status, dict) or type(status.get("ready")) is not bool:
        raise PineconePilotError("Pinecone index status is invalid.")
    if status["ready"]:
        _host_url(payload.get("host"))


def _upsert_body(vectors: list[dict]) -> bytes:
    if not isinstance(vectors, list) or not 1 <= len(vectors) <= 1000:
        raise ValueError("Upsert requires 1 to 1000 public-drug vectors.")
    ids = set()
    for vector in vectors:
        if not isinstance(vector, dict) or set(vector) != {"id", "values", "metadata"}:
            raise ValueError("Invalid public-drug vector fields.")
        record_id = vector["id"]
        if not isinstance(record_id, str) or not record_id.strip() or len(record_id) > 512:
            raise ValueError("Invalid public-drug vector ID.")
        if record_id in ids:
            raise ValueError("Duplicate vector IDs in one batch are not allowed.")
        ids.add(record_id)
        values = vector["values"]
        try:
            valid_values = (
                isinstance(values, list) and len(values) == DIMENSION
                and all(type(value) in (int, float) and math.isfinite(value) for value in values)
                and any(values)
            )
        except OverflowError:
            valid_values = False
        if not valid_values:
            raise ValueError("Each vector requires 768 finite values and a nonzero norm.")
        metadata = vector["metadata"]
        if (
            not isinstance(metadata, dict)
            or not REQUIRED_METADATA_KEYS <= set(metadata) <= METADATA_KEYS
            or any(not isinstance(value, str) or not value.strip() for value in metadata.values())
            or metadata["chunk_type"] not in CHUNK_TYPES
        ):
            raise ValueError("Invalid public-drug metadata.")
        if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > 40_000:
            raise ValueError("Public-drug metadata exceeds the per-record limit.")
    body = json.dumps(
        {"vectors": vectors, "namespace": NAMESPACE},
        ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
    if len(body) > 2_000_000:
        raise ValueError("Upsert batch exceeds 2 MB; use a smaller batch.")
    return body


class PineconePilot:
    def __init__(self, *, ready_attempts: int = 30, poll_interval: float = 2):
        if type(ready_attempts) is not int or not 1 <= ready_attempts <= 120:
            raise ValueError("ready_attempts must be between 1 and 120.")
        if type(poll_interval) not in (int, float) or not 0 <= poll_interval <= 10:
            raise ValueError("poll_interval must be between 0 and 10 seconds.")
        self.ready_attempts = ready_attempts
        self.poll_interval = poll_interval
        self.host: str | None = None
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        if not PINECONE_API_KEY.strip():
            raise PineconePilotError("Pinecone API key is not configured.")
        if self._client is not None:
            raise PineconePilotError("Pinecone client is already open.")
        self.host = None
        self._client = httpx.AsyncClient(timeout=30, follow_redirects=False)
        return self

    async def __aexit__(self, *_args):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, url: str, *, body: bytes | None = None) -> dict:
        if self._client is None:
            raise PineconePilotError("Use PineconePilot inside an async context.")
        try:
            response = await self._client.request(
                method, url, content=body, follow_redirects=False,
                headers={
                    "Api-Key": PINECONE_API_KEY, "X-Pinecone-Api-Version": API_VERSION,
                    "Accept": "application/json", "Content-Type": "application/json",
                },
            )
        except httpx.HTTPError:
            raise PineconePilotError("Pinecone request failed.") from None
        if not 200 <= response.status_code < 300:
            retry_after = response.headers.get("retry-after", "")
            # Only a bounded numeric Retry-After is exposed to the pilot runner.
            # No body, Location, headers, request URL, or provider error is logged.
            if not re.fullmatch(r"\d{1,5}(?:\.\d{1,3})?", retry_after):
                retry_after = None
            raise PineconePilotError(
                "Pinecone request was rejected.", status_code=response.status_code,
                retry_after=retry_after,
            ) from None
        try:
            payload = response.json()
        except ValueError:
            raise PineconePilotError("Pinecone returned invalid JSON.") from None
        if not isinstance(payload, dict):
            raise PineconePilotError("Pinecone returned an invalid response.")
        return payload

    async def describe_index(self) -> dict:
        payload = await self._request("GET", f"{CONTROL_URL}/indexes/{INDEX_NAME}")
        _validate_description(payload)
        return payload

    async def ensure_index(self) -> dict:
        self.host = None
        try:
            description = await self.describe_index()
        except PineconePilotError as exc:
            if exc.status_code != 404:
                raise
            body = json.dumps({
                "name": INDEX_NAME, "vector_type": "dense", "dimension": DIMENSION,
                "metric": METRIC,
                "spec": {"serverless": {"cloud": CLOUD, "region": REGION}},
            }).encode("utf-8")
            try:
                description = await self._request("POST", f"{CONTROL_URL}/indexes", body=body)
                _validate_description(description)
            except PineconePilotError as create_error:
                if create_error.status_code != 409:
                    raise
                # A concurrent creator is acceptable only after the same checks.
                description = await self.describe_index()
        for attempt in range(self.ready_attempts):
            if description["status"]["ready"]:
                self.host = _host_url(description["host"])
                return description
            if attempt < self.ready_attempts - 1:
                await asyncio.sleep(self.poll_interval)
                description = await self.describe_index()
        raise PineconePilotError("Pinecone pilot index did not become ready within the polling limit.")

    async def upsert(self, vectors: list[dict]) -> dict:
        body = _upsert_body(vectors)
        if self.host is None:
            raise PineconePilotError("Call ensure_index before upserting vectors.")
        result = await self._request("POST", f"{_host_url(self.host)}/vectors/upsert", body=body)
        count = result.get("upsertedCount")
        if type(count) is not int or count != len(vectors):
            raise PineconePilotError("Pinecone upsert count did not match the submitted batch.")
        return result

    async def describe_stats(self) -> dict:
        if self.host is None:
            raise PineconePilotError("Call ensure_index before requesting stats.")
        # Raw API statistics only. Fullness is not bytes: serverless scales
        # automatically and a zero fullness value does not mean zero storage.
        # https://docs.pinecone.io/reference/api/2026-04/data-plane/describeindexstats
        return await self._request("POST", f"{_host_url(self.host)}/describe_index_stats", body=b"{}")
