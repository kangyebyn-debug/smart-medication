"""공개 의약품 최대 1,000품목 파일럿. backend에서 -m scripts.run_embedding_pilot 실행."""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import httpx

from app.config import GEMINI_API_KEY, PINECONE_API_KEY, SERVICE_KEY
from app.services.embeddings import EmbeddingError, embed_texts
from app.services.pilot_dataset import build_product_chunks, build_public_chunks, collect_pilot_products
from app.services.pinecone_pilot import PineconePilot, PineconePilotError
from app.services.public_api import DURResponseError


CACHE_DIR = Path(__file__).resolve().parents[1] / ".cache" / "embedding-pilot"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_json(path: Path, value: object) -> None:
    # 중단 시 이전 체크포인트를 보존한다. 공개 API 데이터와 집계만 저장한다.
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def fingerprint(chunk: dict) -> str:
    text = json.dumps(chunk, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def logical_size_estimate(vectors: list[dict]) -> dict:
    # 공식 storage 공식의 입력값 근사. 서버가 측정한 저장 바이트가 아니다.
    # https://docs.pinecone.io/guides/manage-cost/understanding-cost#storage
    vector_bytes = len(vectors) * 768 * 4
    id_bytes = sum(len(vector["id"].encode("utf-8")) for vector in vectors)
    metadata_bytes = sum(len(json.dumps(
        vector["metadata"], ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")) for vector in vectors)
    return {
        "estimate_only": True,
        "dense_float32_bytes": vector_bytes,
        "id_utf8_bytes": id_bytes,
        "metadata_json_utf8_bytes": metadata_bytes,
        "estimated_logical_bytes": vector_bytes + id_bytes + metadata_bytes,
    }


class PilotRun:
    def __init__(self, args: argparse.Namespace, cache_dir: Path = CACHE_DIR):
        self.args = args
        self.cache_dir = cache_dir
        self.started = time.monotonic()
        self.report = {
            "started_at": utc_now(), "status": "running",
            "index_name": "smart-medication-drugs-pilot",
            "namespace": "public-drugs-pilot", "model": "gemini-embedding-001",
            "dimension": 768, "metric": "cosine",
            "requested_products": args.products,
            "batch_size": args.batch_size, "source_concurrency": args.concurrency,
            "rate_limit_events": [], "retry_events": [],
            "stage_seconds": {}, "gemini_requests": 0,
            "upserted_this_run": 0, "reused_embeddings": 0,
            "dur_failed_products": [],
            "server_reported_storage_bytes": None,
            "storage_note": "describe_index_stats는 저장 바이트를 제공하지 않습니다.",
        }

    def persist(self) -> None:
        self.report["elapsed_seconds"] = round(time.monotonic() - self.started, 3)
        save_json(self.cache_dir / "report.json", self.report)

    def log(self, message: str) -> None:
        print(f"[{utc_now()}] {message}", flush=True)

    async def retry(self, service: str, operation):
        for attempt in range(self.args.max_retries + 1):
            try:
                if service == "gemini":
                    self.report["gemini_requests"] += 1
                return await operation()
            except (EmbeddingError, PineconePilotError, httpx.HTTPError) as exc:
                status = getattr(exc, "status_code", None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                retryable = status in (429, 500, 502, 503, 504) or isinstance(
                    exc, httpx.TransportError,
                )
                delay = min(60.0, 2.0 ** (attempt + 1))
                try:
                    delay = max(delay, float(getattr(exc, "retry_after", None) or 0))
                except (ValueError, TypeError):
                    pass
                event = {"at": utc_now(), "service": service, "status": status,
                         "attempt": attempt + 1, "wait_seconds": delay}
                if status == 429:
                    self.report["rate_limit_events"].append(event)
                if retryable:
                    self.report["retry_events"].append(event)
                self.persist()
                if not retryable or attempt >= self.args.max_retries or delay > 3600:
                    raise
                self.log(f"{service}: HTTP {status or 'transport'}; {delay:g}초 후 재시도")
                remaining = delay
                while remaining > 0:
                    await asyncio.sleep(min(remaining, 60))
                    remaining -= min(remaining, 60)

    async def collect_chunks(self) -> list[dict]:
        stage_started = time.monotonic()
        products_path = self.cache_dir / f"products-{self.args.products}.json"
        if products_path.exists():
            products = json.loads(products_path.read_text(encoding="utf-8"))
        else:
            products = await self.retry(
                "public_api", lambda: collect_pilot_products(self.args.products),
            )
            save_json(products_path, products)
        if not isinstance(products, list) or len(products) != self.args.products:
            raise ValueError("요청한 공개 품목 수를 수집하지 못했습니다.")
        self.report["collected_products"] = len(products)
        self.report["stage_seconds"]["collect_products"] = round(time.monotonic() - stage_started, 3)
        self.log(f"공개 의약품 {len(products)}품목 수집 완료")

        stage_started = time.monotonic()
        checkpoint = self.cache_dir / "product-chunks.json"
        completed = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
        semaphore = asyncio.Semaphore(self.args.concurrency)
        count = 0

        async def collect_one(product):
            nonlocal count
            async with semaphore:
                code = str(product["itemSeq"])
                source_hash = hashlib.sha256(json.dumps(
                    product, ensure_ascii=False, sort_keys=True,
                ).encode("utf-8")).hexdigest()
                previous = completed.get(code, {})
                dur_error = None
                if previous.get("source_hash") == source_hash:
                    chunks = previous["chunks"]
                    dur_error = previous.get("dur_error")
                else:
                    try:
                        chunks = await self.retry(
                            "public_api", lambda: build_product_chunks(product),
                        )
                    except (DURResponseError, httpx.HTTPError) as exc:
                        # DUR 실패는 정상 빈 조회가 아니다. e약은요의 공개 본문만
                        # 보존하고 금기 문서를 만들지 않으며 실패 품목을 별도 보고한다.
                        dur_error = {"product_code": code, "error_type": type(exc).__name__}
                        if isinstance(exc, DURResponseError):
                            dur_error["reason"] = str(exc)
                        chunks = build_public_chunks(product)
                        self.log(f"DUR 미확인 품목 {code}: {type(exc).__name__}; e약은요 본문만 사용")
                    completed[code] = {"source_hash": source_hash, "chunks": chunks,
                                       "dur_error": dur_error}
                if dur_error:
                    self.report["dur_failed_products"].append(dur_error)
                count += 1
                if count % 25 == 0 or count == len(products):
                    save_json(checkpoint, completed)
                    self.log(f"DUR 근거·청킹 {count}/{len(products)}품목")
                return chunks

        tasks = [asyncio.create_task(collect_one(product)) for product in products]
        try:
            per_product = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            save_json(checkpoint, completed)
            raise
        chunks = [chunk for group in per_product for chunk in group]
        if not chunks or len({chunk["id"] for chunk in chunks}) != len(chunks):
            raise ValueError("파일럿 청크가 비어 있거나 ID가 중복됩니다.")
        save_json(self.cache_dir / "chunks.json", chunks)
        self.report["chunk_count"] = len(chunks)
        self.report["chunk_types"] = dict(Counter(chunk["metadata"]["chunk_type"] for chunk in chunks))
        self.report["products_with_chunks"] = sum(bool(group) for group in per_product)
        self.report["dur_checked_products"] = len(products) - len(self.report["dur_failed_products"])
        self.report["stage_seconds"]["collect_dur_and_chunk"] = round(time.monotonic() - stage_started, 3)
        self.persist()
        return chunks

    async def embed_and_upsert(self, pinecone: PineconePilot, chunks: list[dict]) -> list[dict]:
        stage_started = time.monotonic()
        checkpoint_dir = self.cache_dir / "embedding-batches"
        checkpoint_dir.mkdir(exist_ok=True)
        cached = {}
        for checkpoint in sorted(checkpoint_dir.glob("*.json")):
            for record in json.loads(checkpoint.read_text(encoding="utf-8")):
                cached[record["id"]] = record
        vectors = []
        for offset in range(0, len(chunks), self.args.batch_size):
            batch = chunks[offset:offset + self.args.batch_size]
            missing = [chunk for chunk in batch if cached.get(chunk["id"], {}).get("hash") != fingerprint(chunk)]
            if missing:
                values = await self.retry("gemini", lambda: embed_texts([chunk["text"] for chunk in missing]))
                if len(values) != len(missing):
                    raise ValueError("임베딩 응답 수가 요청과 다릅니다.")
                new_records = [{"id": chunk["id"], "hash": fingerprint(chunk), "values": embedding}
                               for chunk, embedding in zip(missing, values)]
                batch_hash = hashlib.sha256("".join(record["hash"] for record in new_records).encode()).hexdigest()
                save_json(checkpoint_dir / f"{batch_hash}.json", new_records)
                for record in new_records:
                    cached[record["id"]] = record
                if self.args.request_pause:
                    await asyncio.sleep(self.args.request_pause)
            self.report["reused_embeddings"] += len(batch) - len(missing)
            records = [{"id": chunk["id"], "values": cached[chunk["id"]]["values"],
                        "metadata": chunk["metadata"]} for chunk in batch]
            response = await self.retry("pinecone", lambda: pinecone.upsert(records))
            if response.get("upsertedCount") != len(records):
                raise ValueError("Pinecone upsert 수가 요청과 다릅니다.")
            vectors.extend(records)
            self.report["upserted_this_run"] += len(records)
            self.persist()
            self.log(f"임베딩·upsert {len(vectors)}/{len(chunks)}청크")
        self.report["stage_seconds"]["embed_and_upsert"] = round(time.monotonic() - stage_started, 3)
        return vectors

    async def run(self) -> dict:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.persist()
        try:
            if not all((SERVICE_KEY.strip(), GEMINI_API_KEY.strip(), PINECONE_API_KEY.strip())):
                raise ValueError("SERVICE_KEY, GEMINI_API_KEY, PINECONE_API_KEY 설정을 확인하세요.")
            async with PineconePilot() as pinecone:
                description = await self.retry("pinecone", pinecone.ensure_index)
                self.report["index_spec"] = description.get("spec")
                self.report["initial_index_stats"] = await self.retry("pinecone", pinecone.describe_stats)
                self.persist()
                chunks = await self.collect_chunks()
                vectors = await self.embed_and_upsert(pinecone, chunks)
                self.report["storage_estimate"] = logical_size_estimate(vectors)
                for attempt in range(31):
                    stats = await self.retry("pinecone", pinecone.describe_stats)
                    self.report["final_index_stats"] = stats
                    namespaces = stats.get("namespaces", {})
                    namespace = namespaces.get("public-drugs-pilot", {})
                    count = namespace.get("vector_count", namespace.get("vectorCount", 0))
                    if count == len(vectors):
                        self.report["namespace_vector_count"] = count
                        break
                    if attempt == 30:
                        raise ValueError("Pinecone 통계와 현재 청크 수가 다릅니다. 잔존 벡터 또는 반영 지연을 확인하세요.")
                    await asyncio.sleep(2)
            self.report["status"] = "completed"
            return self.report
        except BaseException as exc:
            self.report["status"] = "interrupted" if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)) else "failed"
            # 외부 URL/에러 본문에는 비밀키가 포함될 수 있어 유형·상태만 기록한다.
            self.report["error"] = {"type": type(exc).__name__, "status": getattr(exc, "status_code", None)}
            raise
        finally:
            self.report["finished_at"] = utc_now()
            self.persist()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--products", type=int, default=1000)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--request-pause", type=float, default=1.0)
    parser.add_argument("--max-retries", type=int, default=5)
    args = parser.parse_args(argv)
    if not 1 <= args.products <= 1000:
        parser.error("파일럿은 1~1000품목만 허용합니다.")
    if not 1 <= args.batch_size <= 100 or not 1 <= args.concurrency <= 8:
        parser.error("배치는 1~100, 수집 동시성은 1~8이어야 합니다.")
    if not 0 <= args.request_pause <= 60 or not 0 <= args.max_retries <= 8:
        parser.error("요청 간격은 0~60초, 재시도는 0~8회여야 합니다.")
    return args


def main():
    runner = PilotRun(parse_args())
    try:
        asyncio.run(runner.run())
    except (Exception, KeyboardInterrupt):
        print("파일럿이 완료되지 않았습니다. .cache/embedding-pilot/report.json의 오류 유형·상태를 확인하세요.", flush=True)
        raise SystemExit(1) from None
    print(json.dumps(runner.report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
