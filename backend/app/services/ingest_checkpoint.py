"""Durable local public-data checkpoints; SQLite transactions are the commit point.

Source rows, chunk text, embedding responses and upsert acknowledgements have
separate states. A successful upsert with a lost local ACK is safe to repeat.
An embedding response lost before commit may be billed: record this uncertainty.
"""

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
import zlib


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def atomic_json(path: Path, value) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


@contextmanager
def single_worker(directory: Path):
    """OS-released file lock, including after an abrupt Windows process exit."""
    directory.mkdir(parents=True, exist_ok=True)
    stream = (directory / "worker.lock").open("a+b")
    stream.seek(0, 2)
    if stream.tell() == 0:
        stream.write(b"0")
        stream.flush()
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise RuntimeError("Another ingestion worker holds the checkpoint lock.") from None
    try:
        yield
    finally:
        stream.close()


class Checkpoint:
    def __init__(self, directory: Path, config: dict):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "checkpoint.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Checkpoint database integrity check failed.")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pages(
                source TEXT, page INTEGER, total INTEGER, size INTEGER, checksum TEXT,
                nrows INTEGER, PRIMARY KEY(source,page));
            CREATE TABLE IF NOT EXISTS records(
                source TEXT, page INTEGER, pos INTEGER, code TEXT, payload TEXT,
                PRIMARY KEY(source,page,pos));
            CREATE INDEX IF NOT EXISTS records_code ON records(code,source);
            CREATE INDEX IF NOT EXISTS records_source_code ON records(source,code);
            CREATE TABLE IF NOT EXISTS products(code TEXT PRIMARY KEY, chunked INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS chunks(
                id TEXT PRIMARY KEY, code TEXT, payload TEXT, checksum TEXT,
                tokens INTEGER, batch TEXT);
            CREATE INDEX IF NOT EXISTS chunks_batch ON chunks(batch,id);
            CREATE TABLE IF NOT EXISTS batches(
                id TEXT PRIMARY KEY, ids TEXT, state TEXT, vectors BLOB,
                checksum TEXT, usage INTEGER, ack_at REAL);
            CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY, batch TEXT, started REAL, status TEXT,
                tokens INTEGER, http_status INTEGER);
        """)
        existing = self.get("config")
        if existing is not None and existing != config:
            self.db.close()
            raise ValueError("Checkpoint model/tokenizer/chunker/index configuration mismatch.")
        self.config = config
        if existing is None:
            self.set("config", config)
            self.set("started_at", time.time())
        manifest = directory / "manifest.json"
        if manifest.exists() and json.loads(manifest.read_text(encoding="utf-8")) != config:
            self.db.close()
            raise ValueError("Checkpoint manifest mismatch.")
        atomic_json(manifest, config)
        # Unknown includes provider acceptance followed by process/network failure.
        with self.db:
            self.db.execute("UPDATE attempts SET status='unknown' WHERE status='in_flight'")

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, canonical(value)))

    def increment(self, key):
        self.set(key, self.get(key, 0) + 1)

    def source_pages(self, source):
        return {r[0] for r in self.db.execute("SELECT page FROM pages WHERE source=?", (source,))}

    def save_page(self, source, page, result, code_field):
        rows = result["items"]
        if (result["page"] != page or type(result["total"]) is not int or result["total"] < 0
                or result["size"] != self.config.get("source_page_size", 100)
                or len(rows) != min(result["size"], max(0, result["total"]-(page-1)*result["size"]))):
            raise ValueError("Source page metadata/count mismatch.")
        known = self.db.execute("SELECT total,size FROM pages WHERE source=? LIMIT 1", (source,)).fetchone()
        if known and (known[0], known[1]) != (result["total"], result["size"]):
            raise ValueError("Public source totals changed during the saved snapshot.")
        checksum = digest(rows)
        repeated = self.db.execute("SELECT page FROM pages WHERE source=? AND checksum=? AND page!=?",
                                   (source, checksum, page)).fetchone()
        if rows and repeated:
            raise ValueError("Public source repeated a previously saved page.")
        values = []
        for pos, row in enumerate(rows):
            code = row.get(code_field)
            if type(code) not in (str, int) or not str(code).strip():
                raise ValueError("Public source row is missing its product code; page not committed.")
            values.append((source, page, pos, str(code).strip(), canonical(row)))
        with self.db:
            self.db.execute("INSERT INTO pages VALUES(?,?,?,?,?,?)",
                            (source, page, result["total"], result["size"], checksum, len(rows)))
            self.db.executemany("INSERT INTO records VALUES(?,?,?,?,?)", values)
            self.db.executemany("INSERT OR IGNORE INTO products(code) VALUES(?)", [(v[3],) for v in values])

    def verify_page(self, source, page):
        saved = self.db.execute("SELECT * FROM pages WHERE source=? AND page=?", (source, page)).fetchone()
        records = self.db.execute("SELECT code,payload FROM records WHERE source=? AND page=? ORDER BY pos", (source, page)).fetchall()
        rows = [json.loads(r[1]) for r in records]
        code_field = "itemSeq" if source == "easy" else "ITEM_SEQ"
        if any(str(payload.get(code_field, "")).strip() != record[0] for payload, record in zip(rows, records)):
            raise ValueError("Saved source row product-code index mismatch.")
        if saved is None or len(rows) != saved["nrows"] or digest(rows) != saved["checksum"]:
            raise ValueError("Saved source page checksum/count mismatch.")

    def source_summary(self):
        result = {}
        for source in ("easy", "dur_products", "permit", "interactions"):
            p = self.db.execute("SELECT COUNT(*),MAX(total),SUM(nrows) FROM pages WHERE source=?", (source,)).fetchone()
            unique = self.db.execute("SELECT COUNT(DISTINCT code) FROM records WHERE source=?", (source,)).fetchone()[0]
            result[source] = {"saved_pages": p[0], "api_total": p[1], "saved_rows": p[2] or 0,
                              "distinct_target_products": unique, "repeated_target_rows": (p[2] or 0) - unique}
        return result

    def rows_for(self, code):
        groups = {s: [] for s in ("easy", "dur_products", "permit", "interactions")}
        for row in self.db.execute("SELECT source,payload FROM records WHERE code=? ORDER BY source,page,pos", (code,)):
            groups[row[0]].append(json.loads(row[1]))
        return groups

    def save_chunks(self, code, chunks, tokenizer):
        product = self.db.execute("SELECT chunked FROM products WHERE code=?", (code,)).fetchone()
        if product is None or product[0]:
            raise ValueError("Chunk checkpoint requires an existing unprocessed product.")
        values = []
        for chunk in chunks:
            tokens = tokenizer.count(chunk["text"])
            if not 0 < tokens <= self.config["chunk_tokens"]:
                raise ValueError("Chunk exceeded its pinned token budget.")
            values.append((chunk["id"], code, canonical(chunk), digest(chunk), tokens, None))
        if len({v[0] for v in values}) != len(values):
            raise ValueError("Duplicate chunk IDs in one product.")
        with self.db:
            self.db.executemany("INSERT INTO chunks VALUES(?,?,?,?,?,?)", values)
            self.db.execute("UPDATE products SET chunked=1 WHERE code=?", (code,))

    def next_batch(self):
        # Resume all existing unacknowledged batches before assigning more text.
        saved = self.db.execute("SELECT id FROM batches WHERE state!='ack' ORDER BY rowid LIMIT 1").fetchone()
        if saved:
            return saved[0]
        chosen, tokens = [], 0
        for row in self.db.execute("SELECT id,tokens FROM chunks WHERE batch IS NULL ORDER BY id LIMIT ?",
                                   (self.config["batch_items"],)):
            # Reserve 16 prompt/special tokens per document in the request budget.
            if tokens + row[1] + 16 > self.config["batch_tokens"]:
                break
            chosen.append(row[0])
            tokens += row[1] + 16
        if not chosen:
            if self.db.execute("SELECT 1 FROM chunks WHERE batch IS NULL LIMIT 1").fetchone():
                raise ValueError("A chunk cannot fit the configured embedding batch.")
            return None
        batch_id = digest({"ids": chosen, "config": self.config})
        with self.db:
            self.db.execute("INSERT INTO batches(id,ids,state) VALUES(?,?,'prepared')", (batch_id, canonical(chosen)))
            self.db.executemany("UPDATE chunks SET batch=? WHERE id=?", [(batch_id, item) for item in chosen])
        return batch_id

    def batch_chunks(self, batch_id):
        ids = json.loads(self.db.execute("SELECT ids FROM batches WHERE id=?", (batch_id,)).fetchone()[0])
        if digest({"ids": ids, "config": self.config}) != batch_id:
            raise ValueError("Embedding batch fingerprint mismatch.")
        result = []
        for record_id in ids:
            row = self.db.execute("SELECT payload,checksum,batch FROM chunks WHERE id=?", (record_id,)).fetchone()
            if row is None or row[2] != batch_id:
                raise ValueError("Embedding batch chunk membership mismatch.")
            chunk = json.loads(row[0])
            if digest(chunk) != row[1]:
                raise ValueError("Saved chunk checksum mismatch.")
            result.append(chunk)
        return result

    def begin_attempt(self, batch_id):
        now = time.time()
        with self.db:
            cursor = self.db.execute("INSERT INTO attempts(batch,started,status) VALUES(?,?,'in_flight')", (batch_id, now))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('last_voyage_request',?)", (canonical(now),))
        return cursor.lastrowid

    def failed_attempt(self, attempt_id, status):
        with self.db:
            self.db.execute("UPDATE attempts SET status=?,http_status=? WHERE id=?",
                            ("rejected" if status else "unknown", status, attempt_id))

    def save_embedding(self, batch_id, attempt_id, result):
        batch = self.db.execute("SELECT state FROM batches WHERE id=?", (batch_id,)).fetchone()
        attempt = self.db.execute("SELECT batch,status FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if (batch is None or batch[0] != "prepared" or attempt is None
                or tuple(attempt) != (batch_id, "in_flight")):
            raise ValueError("Embedding checkpoint batch/attempt state mismatch.")
        self.validate_vectors(result["vectors"], len(self.batch_chunks(batch_id)))
        if type(result["total_tokens"]) is not int or result["total_tokens"] <= 0:
            raise ValueError("Embedding usage must be a positive integer.")
        blob = zlib.compress(canonical(result["vectors"]).encode("utf-8"))
        with self.db:
            self.db.execute("UPDATE batches SET state='embedded',vectors=?,checksum=?,usage=? WHERE id=?",
                            (blob, hashlib.sha256(blob).hexdigest(), result["total_tokens"], batch_id))
            self.db.execute("UPDATE attempts SET status='success',tokens=? WHERE id=?", (result["total_tokens"], attempt_id))

    def vectors(self, batch_id):
        row = self.db.execute("SELECT vectors,checksum FROM batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown embedding batch.")
        if row[0] is None:
            return None
        if hashlib.sha256(row[0]).hexdigest() != row[1]:
            raise ValueError("Saved embedding response checksum mismatch.")
        vectors = json.loads(zlib.decompress(row[0]))
        chunks = self.batch_chunks(batch_id)
        self.validate_vectors(vectors, len(chunks))
        return [{"id": c["id"], "values": v, "metadata": c["metadata"]} for c, v in zip(chunks, vectors)]

    def validate_vectors(self, vectors, count):
        if not isinstance(vectors, list) or len(vectors) != count:
            raise ValueError("Embedding response count mismatch.")
        for vector in vectors:
            if (not isinstance(vector, list) or len(vector) != self.config.get("dimension", 1024)
                    or any(type(v) not in (float, int) or not math.isfinite(v) for v in vector)
                    or not any(vector)):
                raise ValueError("Embedding response vector dimension/value mismatch.")

    def acknowledge(self, batch_id):
        saved = self.db.execute("SELECT state FROM batches WHERE id=?", (batch_id,)).fetchone()
        if saved is None or saved[0] not in ("embedded", "ack"):
            raise ValueError("Only a saved embedding batch can be acknowledged.")
        with self.db:
            self.db.execute("UPDATE batches SET state='ack',ack_at=? WHERE id=?", (time.time(), batch_id))

    def counters(self):
        products, chunked = self.db.execute("SELECT COUNT(*),COALESCE(SUM(chunked),0) FROM products").fetchone()
        chunks, tokens = self.db.execute("SELECT COUNT(*),COALESCE(SUM(tokens),0) FROM chunks").fetchone()
        done = self.db.execute("SELECT COUNT(*) FROM chunks JOIN batches ON chunks.batch=batches.id WHERE state='ack'").fetchone()[0]
        calls, usage, unknown = self.db.execute("SELECT COUNT(*),COALESCE(SUM(tokens),0),COALESCE(SUM(status='unknown'),0) FROM attempts").fetchone()
        return {"products": products, "products_chunked": chunked, "chunks": chunks,
                "local_input_tokens": tokens, "chunks_upserted": done, "embedding_attempts": calls,
                "confirmed_provider_tokens": usage, "uncertain_embedding_attempts": unknown,
                "retries": self.get("retries", 0)}
