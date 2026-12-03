from __future__ import annotations

import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class BlobRef:
    ref_id: str
    sha256: str
    size_bytes: int
    mime: str
    source: str
    path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "mime": self.mime,
            "source": self.source,
        }


@dataclass(frozen=True)
class BlobSlice:
    ref_id: str
    sha256: str
    content: str
    offset: int
    limit: int
    total_chars: int
    has_more: bool


class BlobStore:
    """Content-addressed atomic blob store under .falco/blobs/<sha256[:2]>/<sha256>.blob."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, digest: str) -> Path:
        return self.root_dir / digest[:2] / f"{digest}.blob"

    def _meta_path(self, digest: str) -> Path:
        return self.root_dir / digest[:2] / f"{digest}.meta.json"

    def _atomic_write(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
        try:
            with tmp_path.open("wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def put_bytes(
        self,
        data: bytes,
        *,
        mime: str = "application/octet-stream",
        encoding: str = "utf-8",
        source: str = "unknown",
    ) -> BlobRef:
        digest = hashlib.sha256(data).hexdigest()
        ref_id = f"ref_{digest[:12]}"
        blob_path = self._blob_path(digest)
        meta_path = self._meta_path(digest)

        need_write = True
        if blob_path.exists():
            try:
                existing = blob_path.read_bytes()
                if len(existing) == len(data) and hashlib.sha256(existing).hexdigest() == digest:
                    need_write = False
            except OSError:
                need_write = True

        if need_write:
            self._atomic_write(blob_path, data)

        if not meta_path.exists():
            meta = {
                "ref_id": ref_id,
                "sha256": digest,
                "size_bytes": len(data),
                "mime": mime,
                "encoding": encoding,
                "source": source,
            }
            self._atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8"))

        return BlobRef(
            ref_id=ref_id,
            sha256=digest,
            size_bytes=len(data),
            mime=mime,
            source=source,
            path=blob_path,
        )

    def put_text(
        self,
        text: str,
        *,
        mime: str = "text/plain; charset=utf-8",
        source: str = "unknown",
    ) -> BlobRef:
        return self.put_bytes(text.encode("utf-8"), mime=mime, encoding="utf-8", source=source)

    def resolve_sha256(self, ref_or_sha: str) -> str | None:
        cleaned = ref_or_sha.strip()
        if cleaned.startswith("$ref:"):
            cleaned = cleaned[len("$ref:") :]
        if cleaned.startswith("ref_"):
            prefix = cleaned[len("ref_") :]
            if len(prefix) < 6 or not all(c in "0123456789abcdef" for c in prefix):
                return None
            subdir = self.root_dir / prefix[:2]
            if not subdir.is_dir():
                return None
            matches = sorted(p.stem for p in subdir.glob(f"{prefix}*.blob"))
            if len(matches) == 1:
                return matches[0]
            return None
        if len(cleaned) == 64 and all(c in "0123456789abcdef" for c in cleaned):
            if self._blob_path(cleaned).exists():
                return cleaned
        return None

    def get_bytes(self, sha256: str) -> bytes:
        path = self._blob_path(sha256)
        if not path.exists():
            raise FileNotFoundError(f"Blob not found: {sha256}")
        return path.read_bytes()

    def get_text(self, sha256: str) -> str:
        return self.get_bytes(sha256).decode("utf-8", errors="replace")

    def get_meta(self, sha256: str) -> dict[str, Any]:
        meta_path = self._meta_path(sha256)
        if not meta_path.exists():
            return {"sha256": sha256, "ref_id": f"ref_{sha256[:12]}"}
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def read_slice(self, sha256: str, *, offset: int = 0, limit: int = 6000) -> BlobSlice:
        text = self.get_text(sha256)
        total = len(text)
        safe_offset = max(0, min(offset, total))
        safe_limit = max(1, min(limit, 50_000))
        chunk = text[safe_offset : safe_offset + safe_limit]
        return BlobSlice(
            ref_id=f"ref_{sha256[:12]}",
            sha256=sha256,
            content=chunk,
            offset=safe_offset,
            limit=safe_limit,
            total_chars=total,
            has_more=(safe_offset + len(chunk)) < total,
        )
