"""Resumable, public-only full ingestion. No application/chat route is modified."""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import httpx

from app import config  # Loads backend/.env when launched with the fixed backend cwd.
from app.services.ingest_checkpoint import Checkpoint, atomic_json, digest, single_worker
from app.services.public_ingest import PublicIngestError, SOURCE_SPECS, fetch_page
from app.services.voyage_dataset import CHUNKER_VERSION, build_product_chunks
from app.services.voyage_embeddings import VoyageEmbeddings, VoyageError
from app.services.pinecone_full import PineconeFull, PineconeFullError
from app.services.voyage_tokenizer import SHA256, VoyageTokenizer


BACKEND = Path(__file__).resolve().parents[1]
DIRECTORY = BACKEND / ".cache" / "voyage-full-ingest"
CONFIG = {
    "schema": 1, "chunker": CHUNKER_VERSION, "model": "voyage-4",
    "dimension": 1024, "input_type": "document", "truncation": False,
    "index": "smart-medication-drugs", "namespace": "public-drugs",
    # 2026-11-27: user registered payment; three public-only 114,040-token
    # probes at >=6.1 s start intervals succeeded. This is a conservative
    # operating profile, not proof of the account's full advertised 8M TPM.
    "tokenizer_sha256": SHA256, "chunk_tokens": 7000, "batch_tokens": 120000,
    "batch_items": 100, "metadata_bytes": 38000, "source_page_size": 100,
    "request_pause": 6.1,
    "sources": SOURCE_SPECS,
}
CONFIG["implementation_sha256"] = {
    name: hashlib.sha256((BACKEND / path).read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    for name, path in {
        "runner": "scripts/run_voyage_full_ingest.py",
        "checkpoint": "app/services/ingest_checkpoint.py",
        "sources": "app/services/public_ingest.py",
        "chunker": "app/services/voyage_dataset.py",
        "voyage": "app/services/voyage_embeddings.py",
        "pinecone": "app/services/pinecone_full.py",
        "tokenizer": "app/services/voyage_tokenizer.py",
    }.items()
}
SAFE_ERRORS = (PublicIngestError, VoyageError, PineconeFullError)


def utc(timestamp=None):
    return datetime.fromtimestamp(timestamp or time.time(), timezone.utc).isoformat()


class StopRequested(Exception):
    pass


class FullIngest:
    def __init__(self, directory=DIRECTORY, *, max_retries=5, request_pause=None,
                 source_pause=1, checkpoint_config=None):
        self.directory = directory
        self.checkpoint = Checkpoint(directory, checkpoint_config or CONFIG)
        self.max_retries = max_retries
        self.request_pause = (self.checkpoint.config.get("request_pause", 61)
                              if request_pause is None else request_pause)
        self.source_pause = source_pause
        self.phase = "preflight"
        self.status = "running"
        self.detail = {}
        self.last_heartbeat = 0
        self.last_summary = {}
        self.started = time.time()
        self.tokenizer = None
        self.session_id = f"{os.getpid()}-{int(self.started)}"

    def log(self, event, **fields):
        entry = {"at": utc(), "event": event, "phase": self.phase, **fields}
        with (self.directory / "events.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()

    def heartbeat(self, force=False):
        if not force and time.time() - self.last_heartbeat < 30:
            return
        counters = self.checkpoint.counters()
        preflight_path = self.directory / "preflight.json"
        preflight_tokens = 0
        if preflight_path.exists():
            preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
            if (preflight.get("model") != "voyage-4" or preflight.get("dimension") != 1024
                    or type(preflight.get("confirmed_provider_tokens")) is not int):
                raise ValueError("Preflight usage report is invalid.")
            preflight_tokens = preflight["confirmed_provider_tokens"]
        ingestion_tokens = counters["confirmed_provider_tokens"]
        counters["confirmed_provider_tokens"] += preflight_tokens
        elapsed = time.time() - self.checkpoint.get("started_at")
        report = {
            "status": self.status, "phase": self.phase, "pid": os.getpid(),
            "heartbeat_at": utc(), "started_at": utc(self.checkpoint.get("started_at")),
            "elapsed_seconds": round(elapsed, 1), "current_process_seconds": round(time.time()-self.started, 1),
            **counters, "detail": self.detail, "sources": self.last_summary,
            "ingestion_provider_tokens": ingestion_tokens, "preflight_provider_tokens": preflight_tokens,
            "model": CONFIG["model"], "dimension": CONFIG["dimension"],
            "index": CONFIG["index"], "namespace": CONFIG["namespace"],
            "pacing": {"request_start_interval_seconds": self.request_pause,
                       "batch_budget_tokens": self.checkpoint.config["batch_tokens"],
                       "batch_max_documents": self.checkpoint.config["batch_items"],
                       "concurrency": 1},
            "voyage_actual_billed_usd": None,
            "billing_note": "Usage/Costs dashboard not available to this API worker; do not infer actual billing.",
            "list_price_equivalent_usd_not_bill": round(counters["confirmed_provider_tokens"] / 1e6 * .06, 8),
            "provider_tokens_are_lower_bound": bool(counters["uncertain_embedding_attempts"]),
            "pinecone_measured_storage_bytes": None,
            "storage_note": "describe_index_stats does not report stored bytes; see estimate_only at completion.",
            "product_coverage": self.checkpoint.get("product_coverage"),
            "pinecone_final_stats": self.checkpoint.get("final_stats"),
            "logical_storage_estimate": self.checkpoint.get("logical_storage_estimate"),
        }
        if self.status != "running":
            report["finished_at"] = utc()
        atomic_json(self.directory / "status.json", report)
        if self.status != "running":
            # A final machine-readable report is preserved even after later restarts.
            atomic_json(self.directory / f"report-{self.session_id}.json", report)
            atomic_json(self.directory / "report.json", report)
        self.last_heartbeat = time.time()

    def check_stop(self):
        if (self.directory / "STOP").exists():
            raise StopRequested()
        if shutil.disk_usage(self.directory).free < 512 * 1024 * 1024:
            raise ValueError("Insufficient disk space: a 512 MB safety reserve is required.")

    async def wait(self, seconds):
        end = time.time() + max(0, seconds)
        while time.time() < end:
            self.check_stop()
            self.heartbeat()
            await asyncio.sleep(min(20, max(0, end - time.time())))

    async def retry(self, label, operation, *, voyage=False):
        for attempt in range(self.max_retries + 1):
            self.check_stop()
            if voyage:
                previous = self.checkpoint.get("last_voyage_request", 0)
                await self.wait(previous + self.request_pause - time.time())
            try:
                return await operation()
            except SAFE_ERRORS as exc:
                status = getattr(exc, "status_code", None)
                fatal = getattr(exc, "fatal", False) or getattr(exc, "billing", False)
                retryable = not fatal and (status is None or status in (408, 429) or 500 <= status <= 599)
                self.log("request_error", operation=label, attempt=attempt + 1,
                         http_status=status, error_type=type(exc).__name__, fatal=bool(fatal),
                         billing=bool(getattr(exc, "billing", False)))
                if not retryable or attempt == self.max_retries:
                    raise
                delay = min(900, 61 * 2**attempt)
                provider_delay = getattr(exc, "retry_after", None)
                try:
                    delay = max(delay, min(3600, float(provider_delay or 0)))
                except (ValueError, TypeError):
                    pass
                self.checkpoint.increment("retries")
                self.log("retry_scheduled", operation=label, seconds=delay)
                self.detail = {"waiting_for": label, "retry_at": utc(time.time()+delay)}
                self.heartbeat(force=True)
                await self.wait(delay)

    async def collect(self):
        self.phase = "collect"
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            for source, spec in SOURCE_SPECS.items():
                saved = self.checkpoint.source_pages(source)
                for page in sorted(saved):
                    self.checkpoint.verify_page(source, page)
                row = self.checkpoint.db.execute(
                    "SELECT total FROM pages WHERE source=? LIMIT 1", (source,)).fetchone()
                total = row[0] if row else None
                page = 1
                while total is None or page <= max(1, math.ceil(total / 100)):
                    self.check_stop()
                    self.detail = {"source": source, "page": page,
                                   "total_pages": math.ceil(total/100) if total is not None else None}
                    if page not in saved:
                        result = await self.retry(f"public:{source}:{page}",
                                                  lambda: fetch_page(client, source, page))
                        self.checkpoint.save_page(source, page, result, spec["code_field"])
                        total = result["total"]
                        self.log("source_page_saved", source=source, page=page, total_rows=total)
                        if page % 10 == 0 or page == 1:
                            self.last_summary = self.checkpoint.source_summary()
                        self.heartbeat()
                        await self.wait(self.source_pause)
                    page += 1
                summary = self.checkpoint.source_summary()[source]
                if summary["saved_rows"] != total or summary["saved_pages"] != max(1, math.ceil(total/100)):
                    raise ValueError("Source completeness check failed.")
                self.log("source_complete", source=source, **summary)
        self.last_summary = self.checkpoint.source_summary()
        source_fingerprint = digest([list(row) for row in self.checkpoint.db.execute(
            "SELECT source,page,total,size,checksum FROM pages ORDER BY source,page")])
        previous = self.checkpoint.get("source_fingerprint")
        if previous and previous != source_fingerprint:
            raise ValueError("Source snapshot fingerprint mismatch.")
        self.checkpoint.set("source_fingerprint", source_fingerprint)
        self.checkpoint.set("collection_complete", True)
        self.heartbeat(force=True)

    async def chunk(self):
        self.phase = "chunk"
        # Check resumed text, including acknowledged batches, before trusting state.
        for saved in self.checkpoint.db.execute("SELECT code,payload,checksum FROM chunks"):
            value = json.loads(saved[1])
            if digest(value) != saved[2] or value["metadata"]["product_code"] != saved[0]:
                raise ValueError("Saved chunk checksum/product-code mismatch.")
        pending = self.checkpoint.db.execute("SELECT code FROM products WHERE chunked=0 ORDER BY code")
        for row in pending:
            self.check_stop()
            code = row[0]
            rows = self.checkpoint.rows_for(code)
            chunks = build_product_chunks(
                code, easy_rows=rows["easy"], dur_product_rows=rows["dur_products"],
                permit_rows=rows["permit"], interaction_rows=rows["interactions"],
                tokenizer=self.tokenizer, max_tokens=CONFIG["chunk_tokens"],
                max_metadata_bytes=CONFIG["metadata_bytes"],
            )
            self.checkpoint.save_chunks(code, chunks, self.tokenizer)
            self.detail = {"product_code": code, "last_product_chunks": len(chunks)}
            self.heartbeat()
            # Yield so cancellation/heartbeat stays responsive between products.
            await asyncio.sleep(0)
        counts = self.checkpoint.counters()
        if counts["products"] != counts["products_chunked"]:
            raise ValueError("Not all collected products were processed into chunks.")
        if not counts["chunks"]:
            raise ValueError("The collected snapshot produced no retrievable chunks.")
        self.checkpoint.set("chunking_complete", True)
        product_union = self.checkpoint.db.execute(
            "SELECT COUNT(DISTINCT code) FROM records WHERE source!='interactions'").fetchone()[0]
        without_chunks = self.checkpoint.db.execute(
            "SELECT COUNT(*) FROM products WHERE code NOT IN (SELECT code FROM chunks)").fetchone()[0]
        self.checkpoint.set("product_coverage", {
            "three_source_product_union": product_union,
            "interaction_only_extra_targets": counts["products"] - product_union,
            "products_without_retrievable_text": without_chunks,
        })
        self.log("chunking_complete", **counts, product_coverage=self.checkpoint.get("product_coverage"))
        self.heartbeat(force=True)

    async def embed_and_upsert(self, pinecone, voyage):
        self.phase = "embed_upsert"
        while (batch_id := self.checkpoint.next_batch()) is not None:
            self.check_stop()
            chunks = self.checkpoint.batch_chunks(batch_id)
            self.detail = {"batch_id": batch_id, "batch_chunks": len(chunks)}
            vectors = self.checkpoint.vectors(batch_id)
            if vectors is None:
                # Each interrupted attempt is explicit; no hidden unlimited restarts.
                lost = self.checkpoint.db.execute(
                    "SELECT COUNT(*) FROM attempts WHERE batch=? AND status='unknown'", (batch_id,)).fetchone()[0]
                if lost >= 3:
                    raise ValueError("Three uncertain embedding attempts for a batch; stopped to protect quota.")
                async def request():
                    uncertain = self.checkpoint.db.execute(
                        "SELECT COUNT(*) FROM attempts WHERE batch=? AND status='unknown'", (batch_id,)).fetchone()[0]
                    if uncertain >= 3:
                        raise ValueError("Three uncertain embedding attempts for a batch; stopped to protect quota.")
                    attempt_id = self.checkpoint.begin_attempt(batch_id)
                    try:
                        result = await voyage.embed([c["text"] for c in chunks])
                    except SAFE_ERRORS as exc:
                        self.checkpoint.failed_attempt(attempt_id, getattr(exc, "status_code", None))
                        raise
                    self.checkpoint.save_embedding(batch_id, attempt_id, result)
                    return result
                await self.retry("voyage_embeddings", request, voyage=True)
                vectors = self.checkpoint.vectors(batch_id)
            # 100 long vectors may exceed the byte limit: bounded 20-record writes.
            for start in range(0, len(vectors), 20):
                part = vectors[start:start+20]
                await self.retry("pinecone_upsert", lambda: pinecone.upsert(part))
            self.checkpoint.acknowledge(batch_id)
            self.log("batch_acknowledged", batch_id=batch_id, batch_chunks=len(chunks),
                     **self.checkpoint.counters())
            self.heartbeat(force=True)

    async def finish(self, pinecone):
        self.phase = "verify"
        expected = self.checkpoint.counters()["chunks"]
        stats = None
        for attempt in range(12):
            stats = await self.retry("pinecone_stats", pinecone.describe_stats)
            namespace = stats.get("namespaces", {}).get(CONFIG["namespace"], {})
            actual = namespace.get("vectorCount", namespace.get("vector_count", 0))
            if actual == expected:
                break
            if attempt == 11:
                raise ValueError("Final namespace vector count differs from the full chunk snapshot.")
            await self.wait(10)
        metadata_bytes = id_bytes = 0
        for row in self.checkpoint.db.execute("SELECT id,payload FROM chunks"):
            metadata_bytes += len(json.dumps(json.loads(row[1])["metadata"], ensure_ascii=False).encode("utf-8"))
            id_bytes += len(row[0].encode("utf-8"))
        self.checkpoint.set("final_stats", stats)
        self.checkpoint.set("logical_storage_estimate", {
            "estimate_only": True, "float32_vector_bytes": expected*1024*4,
            "metadata_json_bytes": metadata_bytes, "id_utf8_bytes": id_bytes,
            "estimated_logical_bytes": expected*1024*4+metadata_bytes+id_bytes,
            "not_physical_or_billed_storage": True,
        })
        self.status = "completed"
        self.detail = {"pinecone_stats": stats, "product_coverage": self.checkpoint.get("product_coverage"),
                       "logical_storage_estimate": self.checkpoint.get("logical_storage_estimate")}
        self.log("completed", **self.checkpoint.counters())
        self.heartbeat(force=True)

    async def run(self):
        try:
            for key in ("SERVICE_KEY", "VOYAGE_API_KEY", "PINECONE_API_KEY"):
                if not os.getenv(key, "").strip():
                    raise ValueError("Required ingestion credential is not configured.")
            self.log("worker_started", session_id=self.session_id, config_fingerprint=digest(CONFIG))
            self.heartbeat(force=True)
            self.tokenizer = await VoyageTokenizer.load(self.directory)
            async with PineconeFull() as pinecone, VoyageEmbeddings() as voyage:
                await self.retry("pinecone_ensure", pinecone.ensure_index)
                await self.collect()
                await self.chunk()
                await self.embed_and_upsert(pinecone, voyage)
                await self.finish(pinecone)
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            with self.checkpoint.db:
                self.checkpoint.db.execute("UPDATE attempts SET status='unknown' WHERE status='in_flight'")
            self.status = "stopped" if isinstance(exc, (StopRequested, KeyboardInterrupt)) else "failed"
            # Only our provider errors have intentionally credential-free messages.
            message = str(exc) if isinstance(exc, SAFE_ERRORS + (ValueError,)) else type(exc).__name__
            self.detail = {"error_type": type(exc).__name__, "message": message,
                           "http_status": getattr(exc, "status_code", None),
                           "billing_limit": bool(getattr(exc, "billing", False)),
                           "resume": "Fix the cause, then run the same launcher; checkpoints are preserved."}
            self.log("worker_stopped", status=self.status, **self.detail)
            self.last_summary = self.checkpoint.source_summary()
            self.heartbeat(force=True)
            return 2
        finally:
            self.checkpoint.close()


def launch_detached():
    if os.name != "nt":
        raise RuntimeError("This launcher is specifically for Windows detached operation.")
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    with single_worker(DIRECTORY):
        pass  # A running worker must not be displaced or have its status overwritten.
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    with (DIRECTORY / "worker-console.log").open("ab") as output:
        child = subprocess.Popen(
            [sys.executable, "-B", "-m", "scripts.run_voyage_full_ingest", "--worker"],
            cwd=BACKEND, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            close_fds=True, env=env,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    atomic_json(DIRECTORY / "launch.json", {"pid": child.pid, "launched_at": utc(), "backend_cwd": str(BACKEND)})
    print(json.dumps({"detached_pid": child.pid, "status_file": str(DIRECTORY / "status.json")}, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--detach", action="store_true", help="Launch a Windows detached worker with fixed safe defaults.")
    group.add_argument("--status", action="store_true", help="Read local status only; no API requests.")
    group.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.status:
        path = DIRECTORY / "status.json"
        print(path.read_text(encoding="utf-8") if path.exists() else '{"status":"not_started"}')
        return 0
    if options.detach:
        launch_detached()
        return 0
    # Never depend on the user's terminal cwd for dotenv resolution.
    os.chdir(BACKEND)
    from dotenv import load_dotenv
    load_dotenv(BACKEND / ".env")
    with single_worker(DIRECTORY):
        return asyncio.run(FullIngest().run())


if __name__ == "__main__":
    sys.exit(main())
