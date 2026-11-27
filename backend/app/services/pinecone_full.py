"""Production Voyage index, isolated from the 768-dimensional Gemini pilot."""

import asyncio
import json
import math

from app.services.pinecone_pilot import (
    CLOUD, CONTROL_URL, METADATA_KEYS, REGION, REQUIRED_METADATA_KEYS, CHUNK_TYPES,
    PineconePilot, PineconePilotError, _host_url,
)


# Verified against Voyage's official model table on 2026-11-27:
# https://docs.voyageai.com/docs/embeddings (voyage-4 default 1024, NOT 768).
# Starter region and REST 2026-04 transport stay the same as the verified pilot.
INDEX_NAME = "smart-medication-drugs"
DIMENSION = 1024
NAMESPACE = "public-drugs"


class PineconeFullError(Exception):
    def __init__(self, message, *, status_code=None, retry_after=None, fatal=False):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.fatal = fatal


def validate_description(payload):
    serverless = payload.get("spec", {}).get("serverless", {})
    if (payload.get("name") != INDEX_NAME or payload.get("dimension") != DIMENSION
            or payload.get("metric") != "cosine" or payload.get("vector_type") != "dense"
            or serverless.get("cloud") != CLOUD or serverless.get("region") != REGION
            or serverless.get("read_capacity", {"mode": "OnDemand"}).get("mode") != "OnDemand"
            or payload.get("embed") is not None):
        raise PineconeFullError("Production index configuration does not match Voyage 1024.", fatal=True)
    status = payload.get("status")
    if not isinstance(status, dict) or type(status.get("ready")) is not bool:
        raise PineconeFullError("Production index ready status is invalid.", fatal=True)
    if status["ready"]:
        try:
            _host_url(payload.get("host"))
        except PineconePilotError:
            raise PineconeFullError("Production index host is invalid.", fatal=True) from None


def upsert_body(vectors):
    if not isinstance(vectors, list) or not 1 <= len(vectors) <= 1000:
        raise ValueError("Upsert requires 1 to 1000 vectors.")
    seen = set()
    for vector in vectors:
        if not isinstance(vector, dict) or set(vector) != {"id", "values", "metadata"}:
            raise ValueError("Invalid production vector fields.")
        record_id = vector["id"]
        if (not isinstance(record_id, str) or not record_id.strip() or len(record_id) > 512
                or record_id in seen):
            raise ValueError("Invalid or duplicate production vector ID.")
        seen.add(record_id)
        values = vector["values"]
        if (not isinstance(values, list) or len(values) != DIMENSION
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)
                or not any(values)):
            raise ValueError("Production vectors require 1024 finite, nonzero values.")
        metadata = vector["metadata"]
        if (not isinstance(metadata, dict)
                or not REQUIRED_METADATA_KEYS <= set(metadata) <= METADATA_KEYS
                or metadata["chunk_type"] not in CHUNK_TYPES
                or any(not isinstance(v, str) or not v.strip() for v in metadata.values())
                or len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > 40_000):
            raise ValueError("Invalid production metadata or per-record byte limit exceeded.")
    body = json.dumps({"vectors": vectors, "namespace": NAMESPACE}, ensure_ascii=False,
                      allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(body) > 2_000_000:
        raise ValueError("Production upsert exceeds the 2 MB request limit.")
    return body


class PineconeFull(PineconePilot):
    """Reuse only the existing credential-safe HTTP transport, never pilot writes."""
    async def __aenter__(self):
        try:
            return await super().__aenter__()
        except PineconePilotError:
            raise PineconeFullError("Pinecone key/client is not configured.", fatal=True) from None

    async def _request(self, method, url, *, body=None):
        try:
            return await super()._request(method, url, body=body)
        except PineconePilotError as exc:
            raise PineconeFullError(
                "Pinecone production request failed.", status_code=exc.status_code,
                retry_after=exc.retry_after, fatal=exc.status_code in (401, 402, 403),
            ) from None

    async def describe_index(self):
        payload = await self._request("GET", f"{CONTROL_URL}/indexes/{INDEX_NAME}")
        validate_description(payload)
        return payload

    async def ensure_index(self):
        self.host = None
        try:
            description = await self.describe_index()
        except PineconeFullError as exc:
            if exc.status_code != 404:
                raise
            body = json.dumps({
                "name": INDEX_NAME, "vector_type": "dense", "dimension": DIMENSION,
                "metric": "cosine", "spec": {"serverless": {"cloud": CLOUD, "region": REGION}},
            }).encode("utf-8")
            try:
                description = await self._request("POST", f"{CONTROL_URL}/indexes", body=body)
                validate_description(description)
            except PineconeFullError as create_error:
                if create_error.status_code != 409:
                    raise
                description = await self.describe_index()
        for attempt in range(self.ready_attempts):
            if description["status"]["ready"]:
                self.host = _host_url(description["host"])
                return description
            if attempt < self.ready_attempts - 1:
                await asyncio.sleep(self.poll_interval)
                description = await self.describe_index()
        raise PineconeFullError("Production index did not become ready within the polling limit.")

    async def upsert(self, vectors):
        body = upsert_body(vectors)
        if self.host is None:
            raise PineconeFullError("Ensure the production index before upsert.", fatal=True)
        payload = await self._request("POST", f"{_host_url(self.host)}/vectors/upsert", body=body)
        if type(payload.get("upsertedCount")) is not int or payload["upsertedCount"] != len(vectors):
            raise PineconeFullError("Production upsert acknowledgement count mismatch.")
        return payload

    async def describe_stats(self):
        if self.host is None:
            raise PineconeFullError("Ensure the production index before requesting stats.", fatal=True)
        return await self._request("POST", f"{_host_url(self.host)}/describe_index_stats", body=b"{}")
