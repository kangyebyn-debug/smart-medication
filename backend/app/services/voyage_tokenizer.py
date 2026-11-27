"""Pinned public Voyage tokenizer; no embedding requests or credentials here."""

import hashlib
from pathlib import Path

import httpx
from tokenizers import Tokenizer


# Official model/tokenizer guidance checked 2026-11-27:
# https://docs.voyageai.com/docs/tokenization
# Pin both the public artifact revision and bytes, never follow a mutable main.
REVISION = "44f3b2ae4ddf33403ed4dd66bec3fa48ff7dbbf9"
SHA256 = "c0382117ea329cdf097041132f6d735924b697924d6f6fc3945713e96ce87539"
URL = f"https://huggingface.co/voyageai/voyage-4/resolve/{REVISION}/tokenizer.json"


class VoyageTokenizer:
    def __init__(self, path: Path):
        if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256:
            raise ValueError("Pinned Voyage tokenizer checksum mismatch.")
        self.tokenizer = Tokenizer.from_file(str(path))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()

    def count(self, text: str) -> int:
        return len(self.tokenizer.encode(text, add_special_tokens=True).ids)

    @classmethod
    async def load(cls, directory: Path):
        path = directory / "tokenizer.json"
        if not path.exists():
            async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
                try:
                    response = await client.get(URL)
                    response.raise_for_status()
                except httpx.HTTPError:
                    raise RuntimeError("Public Voyage tokenizer download failed.") from None
            data = response.content
            if hashlib.sha256(data).hexdigest() != SHA256:
                raise ValueError("Downloaded Voyage tokenizer checksum mismatch.")
            directory.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(data)
            temporary.replace(path)
        return cls(path)
