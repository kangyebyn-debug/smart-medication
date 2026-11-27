"""Small Voyage client for public medication-document ingestion only.

The ingestion runner owns pacing, retries, and the durable checkpoint. This
client makes one embedding request per batch and never logs provider bodies.
"""

import math
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app import config  # Loads backend/.env; the credential itself is read below.


MODEL = "voyage-4"
DIMENSIONS = 1024
URL = "https://api.voyageai.com/v1/embeddings"


class VoyageError(Exception):
    """Safe diagnostic fields; no provider body, input text, or token is exposed."""

    def __init__(
        self,
        message: str = "Voyage embedding request failed.",
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        fatal: bool = False,
        billing: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.fatal = fatal or billing
        self.billing = billing


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        seconds = (date - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _is_billing_failure(response: httpx.Response) -> bool:
    if response.status_code == 402:
        return True
    # Voyage can return a spending-cap failure as HTTP 429. Inspect only to
    # classify it; never propagate a provider message to logs or exceptions.
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error", payload)
    if isinstance(error, dict):
        description = " ".join(
            str(error.get(field, "")) for field in ("code", "type", "message")
        ).lower()
    elif isinstance(error, str):
        description = error.lower()
    else:
        return False
    return any(marker in description for marker in (
        "billing", "payment", "insufficient credit", "insufficient_credits",
        "spending limit", "spending_limit", "hard limit", "hard_limit",
        "credit balance", "out of credits",
        "spend", "budget", "insufficient_quota", "monthly limit", "usage limit",
    )) or ("quota" in description and not any(marker in description for marker in (
        "rate", "per minute", "tpm", "rpm",
    )))


def _vectors(payload: object, count: int) -> dict:
    if not isinstance(payload, dict):
        raise VoyageError("Voyage embedding response is invalid.", fatal=True)
    if payload.get("model", MODEL) != MODEL:
        raise VoyageError("Voyage embedding model does not match the pinned model.", fatal=True)
    data = payload.get("data")
    usage = payload.get("usage")
    if not isinstance(data, list) or len(data) != count or not isinstance(usage, dict):
        raise VoyageError("Voyage embedding response is invalid.", fatal=True)
    total_tokens = usage.get("total_tokens")
    if type(total_tokens) is not int or total_tokens <= 0:
        raise VoyageError("Voyage embedding response is invalid.", fatal=True)
    ordered: list[list[float] | None] = [None] * count
    for item in data:
        if not isinstance(item, dict):
            raise VoyageError("Voyage embedding response is invalid.", fatal=True)
        index = item.get("index")
        embedding = item.get("embedding")
        if (type(index) is not int or not 0 <= index < count or ordered[index] is not None
                or not isinstance(embedding, list) or len(embedding) != DIMENSIONS):
            raise VoyageError("Voyage embedding response is invalid.", fatal=True)
        vector = []
        for value in embedding:
            if type(value) not in (int, float):
                raise VoyageError("Voyage embedding response is invalid.", fatal=True)
            try:
                number = float(value)
            except (ValueError, OverflowError):
                raise VoyageError("Voyage embedding response is invalid.", fatal=True) from None
            if not math.isfinite(number):
                raise VoyageError("Voyage embedding response is invalid.", fatal=True)
            vector.append(number)
        if not any(vector):
            raise VoyageError("Voyage embedding response is invalid.", fatal=True)
        ordered[index] = vector
    if any(vector is None for vector in ordered):
        raise VoyageError("Voyage embedding response is invalid.", fatal=True)
    return {"vectors": ordered, "total_tokens": total_tokens}


class VoyageEmbeddings:
    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._owns_client = client is None

    async def __aenter__(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60, follow_redirects=False)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def embed(self, texts: list[str]) -> dict:
        if (not isinstance(texts, list) or not texts
                or len(texts) > 100
                or any(not isinstance(text, str) or not text.strip() for text in texts)):
            raise ValueError("texts must contain 1 to 100 non-empty strings")
        api_key = os.getenv("VOYAGE_API_KEY", "").strip()
        if not api_key:
            raise VoyageError("Voyage embedding API key is not configured.", fatal=True)
        if self._client is None:
            raise RuntimeError("Use VoyageEmbeddings as an async context manager.")
        body = {
            "input": texts,
            "model": MODEL,
            "input_type": "document",
            "truncation": False,
            "output_dimension": DIMENSIONS,
            "output_dtype": "float",
        }
        try:
            response = await self._client.post(
                URL,
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                json=body,
            )
        except httpx.HTTPError:
            raise VoyageError() from None
        if response.is_error:
            billing = _is_billing_failure(response)
            status = response.status_code
            raise VoyageError(
                status_code=status,
                retry_after=_retry_after(response.headers.get("Retry-After")),
                fatal=billing or (400 <= status < 500 and status not in (408, 429)),
                billing=billing,
            )
        try:
            return _vectors(response.json(), len(texts))
        except ValueError:
            raise VoyageError("Voyage embedding response is invalid.", fatal=True) from None
