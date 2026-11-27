"""Gemini embedding client for public medication text.

Only public catalog text should be passed here, never a user's medication list or
chat history. The caller controls collection and batching across rate limits.
"""

import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app import config


MODEL = "gemini-embedding-001"
DIMENSIONS = 768
BATCH_SIZE = 100
_TASK_TYPES = {
    "RETRIEVAL_DOCUMENT",
    "RETRIEVAL_QUERY",
    "SEMANTIC_SIMILARITY",
    "CLASSIFICATION",
    "CLUSTERING",
    "QUESTION_ANSWERING",
    "FACT_VERIFICATION",
    "CODE_RETRIEVAL_QUERY",
}


class EmbeddingError(Exception):
    """A safe-to-log embedding failure, without provider text or credentials."""

    def __init__(
        self,
        message: str = "Gemini embedding request failed.",
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _retry_after(header: str | None) -> float | None:
    if not header:
        return None
    try:
        seconds = float(header)
    except ValueError:
        try:
            date = parsedate_to_datetime(header)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        seconds = (date - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _normalized_embeddings(payload: object, expected_count: int) -> list[list[float]]:
    if not isinstance(payload, dict):
        raise EmbeddingError("Gemini embedding response is invalid.")
    embeddings = payload.get("embeddings")
    if not isinstance(embeddings, list) or len(embeddings) != expected_count:
        raise EmbeddingError("Gemini embedding response is invalid.")

    result = []
    for embedding in embeddings:
        if not isinstance(embedding, dict):
            raise EmbeddingError("Gemini embedding response is invalid.")
        values = embedding.get("values")
        if not isinstance(values, list) or len(values) != DIMENSIONS:
            raise EmbeddingError("Gemini embedding response is invalid.")
        numbers = []
        try:
            for value in values:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError
                numbers.append(number)
        except (ValueError, OverflowError):
            raise EmbeddingError("Gemini embedding response is invalid.") from None
        length = math.hypot(*numbers)
        if length == 0 or not math.isfinite(length):
            raise EmbeddingError("Gemini embedding response is invalid.")
        result.append([value / length for value in numbers])
    return result


async def embed_texts(
    texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT"
) -> list[list[float]]:
    """Embed public text in input order and L2-normalize the reduced vectors.

    Google's batchEmbedContents API returns embeddings in request order. The
    gemini-embedding-001 768-dimensional output needs manual normalization.
    Errors are not retried here: the ingestion driver decides how to pause or
    resume after quota exhaustion.
    """
    if not isinstance(texts, list) or any(
        not isinstance(item, str) or not item.strip() for item in texts
    ):
        raise ValueError("texts must be a list of non-empty strings")
    if not isinstance(task_type, str) or task_type not in _TASK_TYPES:
        raise ValueError("unsupported embedding task type")
    if not texts:
        return []
    if not config.GEMINI_API_KEY.strip():
        raise EmbeddingError("Gemini embedding API key is not configured.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:batchEmbedContents"
    headers = {"x-goog-api-key": config.GEMINI_API_KEY, "Accept": "application/json"}
    result: list[list[float]] = []
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            for start in range(0, len(texts), BATCH_SIZE):
                batch = texts[start:start + BATCH_SIZE]
                # The v1beta discovery schema marks these top-level fields as
                # deprecated in favor of embedContentConfig. However, a live
                # gemini-embedding-001 request on 2026-11-27 returned 3072
                # dimensions when configured there and 768 only when these
                # fields were top-level. Keep the tested model-specific form.
                # https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta
                body = {"requests": [
                    {
                        "model": f"models/{MODEL}",
                        "content": {"parts": [{"text": item}]},
                        "taskType": task_type,
                        "outputDimensionality": DIMENSIONS,
                    }
                    for item in batch
                ]}
                response = await client.post(url, headers=headers, json=body)
                if response.is_error:
                    raise EmbeddingError(
                        status_code=response.status_code,
                        retry_after=_retry_after(response.headers.get("Retry-After")),
                    )
                try:
                    payload = response.json()
                except ValueError:
                    raise EmbeddingError("Gemini embedding response is invalid.") from None
                result.extend(_normalized_embeddings(payload, len(batch)))
    except httpx.HTTPError:
        raise EmbeddingError() from None
    return result
