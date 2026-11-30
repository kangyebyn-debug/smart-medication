"""Build a small, public-only medication identity snapshot from a checkpoint.

Example (from backend/):
    python scripts/build_drug_identity_index.py

The 7 GB ingest checkpoint is opened read-only. The completed SQLite file is
linked into place atomically, and an existing output is never overwritten.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
from app.services.product_identity import DEFAULT_INDEX_PATH, SCHEMA_VERSION, normalize_name


DEFAULT_CHECKPOINT = BACKEND / ".cache" / "voyage-full-ingest" / "checkpoint.sqlite3"
_PERMIT_INGREDIENT = re.compile(r"(?:^|[;|])\s*성분명\s*:\s*([^;|]+)")
_STRENGTH = re.compile(
    r"\d+(?:[./,-]\d+)*\s*(?:마이크로그램|마이크로그람|밀리그램|밀리그람|밀리리터|그램|그람|mg|mcg|ml|g|iu|%)",
    re.I,
)
_FORMS = ("연질캡슐", "서방캡슐", "주사액", "현탁액", "서방정", "캡슐", "시럽", "크림",
          "연고", "과립", "주사", "산제", "액제", "정", "주", "액", "산")


def parse_ingredients(value: object, source: str) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return []
    if source == "permit":
        names = _PERMIT_INGREDIENT.findall(value)
    elif source == "dur_products":
        # DUR's MATERIAL_NAME is a comma-separated substance/amount/standard
        # tuple, sometimes repeated with a semicolon or vertical bar.
        names = [piece.split(",", 1)[0] for piece in re.split(r"[;|]", value)
                 if "," in piece]
    else:
        names = []
    result = []
    seen = set()
    for name in names:
        name = name.strip()
        norm = normalize_name(name)
        if len(norm) >= 3 and norm not in seen:
            result.append(name)
            seen.add(norm)
    return result


def _source_fields(source: str, payload: dict) -> tuple[str, str, str, list[str]]:
    if source == "easy":
        return (str(payload.get("itemSeq") or "").strip(),
                str(payload.get("itemName") or "").strip(),
                str(payload.get("entpName") or "").strip(), [])
    return (str(payload.get("ITEM_SEQ") or "").strip(),
            str(payload.get("ITEM_NAME") or "").strip(),
            str(payload.get("ENTP_NAME") or "").strip(),
            parse_ingredients(payload.get("MATERIAL_NAME"), source))


def _form_and_strength(name: str) -> tuple[str, str]:
    base = name.split("(", 1)[0]
    strength_match = _STRENGTH.search(base)
    strength = strength_match.group().strip() if strength_match else ""
    before_strength = base[:strength_match.start()] if strength_match else base
    form = next((form for form in _FORMS if before_strength.endswith(form)), "")
    return form, strength


def _aliases(name: str, ingredients: list[str]) -> set[tuple[str, str]]:
    aliases: set[tuple[str, str]] = set()
    for variant in (name, name.split("(", 1)[0].strip()):
        norm = normalize_name(variant)
        if len(norm) >= 3:
            aliases.add((norm, "name"))
    base = name.split("(", 1)[0].strip()
    stem = re.split(r"\d", base, maxsplit=1)[0].rstrip("- ")
    if len(normalize_name(stem)) >= 3:
        aliases.add((normalize_name(stem), "brand"))
        for form in _FORMS:
            if stem.endswith(form) and len(normalize_name(stem[:-len(form)])) >= 3:
                aliases.add((normalize_name(stem[:-len(form)]), "brand"))
                break
    for ingredient in ingredients:
        norm = normalize_name(ingredient)
        if len(norm) >= 3:
            aliases.add((norm, "ingredient"))
    return aliases


def build_index(checkpoint_path: Path | str, output_path: Path | str) -> dict:
    source_path = Path(checkpoint_path).resolve()
    target = Path(output_path).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Public checkpoint does not exist: {source_path}")
    if target.exists():
        raise FileExistsError(f"Identity index already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    products: dict[str, dict] = {}
    source_counts: dict[str, int] = {}
    # mode=ro reads a live checkpoint's committed WAL safely; it cannot write
    # tables, checkpoints, embeddings, or source records.
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source_db:
        source_db.execute("PRAGMA query_only=ON")
        if source_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone() is None:
            raise ValueError("Checkpoint has no records table.")
        for source in ("permit", "dur_products", "easy"):
            count = 0
            for code, payload_text in source_db.execute(
                "SELECT code,payload FROM records WHERE source=? ORDER BY code,page,pos", (source,)
            ):
                count += 1
                payload = json.loads(payload_text)
                if not isinstance(payload, dict):
                    raise ValueError("Checkpoint record payload is not an object.")
                actual_code, name, manufacturer, ingredients = _source_fields(source, payload)
                if str(code).strip() != actual_code:
                    raise ValueError("Checkpoint product code differs from source payload.")
                if not name:
                    continue
                if code not in products:
                    products[code] = {
                        "drug_name": name, "manufacturer": manufacturer,
                        "ingredients": ingredients, "source": source,
                    }
                else:
                    product = products[code]
                    if not product["manufacturer"]:
                        product["manufacturer"] = manufacturer
                    if not product["ingredients"]:
                        product["ingredients"] = ingredients
            source_counts[source] = count

    fd, temporary = tempfile.mkstemp(prefix=".products-", suffix=".sqlite3", dir=target.parent)
    os.close(fd)
    temp_path = Path(temporary)
    try:
        with closing(sqlite3.connect(temp_path)) as db:
            db.executescript("""
                CREATE TABLE products(
                    code TEXT PRIMARY KEY, drug_name TEXT NOT NULL, name_norm TEXT NOT NULL,
                    manufacturer TEXT NOT NULL, form TEXT NOT NULL, strength TEXT NOT NULL,
                    ingredients TEXT NOT NULL, source TEXT NOT NULL
                );
                CREATE INDEX products_name_norm ON products(name_norm,code);
                CREATE TABLE aliases(
                    alias TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
                    PRIMARY KEY(alias,code,kind)
                ) WITHOUT ROWID;
                CREATE INDEX aliases_code ON aliases(code,alias);
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            with db:
                for code, product in sorted(products.items()):
                    name = product["drug_name"]
                    form, strength = _form_and_strength(name)
                    db.execute("INSERT INTO products VALUES(?,?,?,?,?,?,?,?)", (
                        code, name, normalize_name(name), product["manufacturer"], form,
                        strength, json.dumps(product["ingredients"], ensure_ascii=False),
                        product["source"],
                    ))
                    db.executemany("INSERT OR IGNORE INTO aliases VALUES(?,?,?)", (
                        (alias, code, kind) for alias, kind in _aliases(name, product["ingredients"])
                    ))
                db.execute("INSERT INTO meta VALUES(?,?)", (
                    "built_at", datetime.now(timezone.utc).isoformat()
                ))
                db.execute("INSERT INTO meta VALUES(?,?)", (
                    "source_counts", json.dumps(source_counts, sort_keys=True)
                ))
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Built identity index failed integrity check.")
            alias_count = db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]
        # Hard-link creation is atomic and fails if the target exists, including
        # when another builder finishes between our initial check and here.
        os.link(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)
    return {"products": len(products), "aliases": alias_count,
            "source_records": source_counts, "output": str(target)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--output", type=Path, default=DEFAULT_INDEX_PATH)
    args = parser.parse_args()
    print(json.dumps(build_index(args.checkpoint, args.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
