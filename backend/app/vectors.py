"""Read-only, lazily loaded immutable cosine snapshots. No network operations."""
from __future__ import annotations

import hashlib
import html
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from . import config

MODEL = "qwen/qwen3-embedding-4b"
DIMENSION = 2560


class VectorError(Exception):
    def __init__(self, code="vector_index_invalid", status=503):
        self.code, self.status = code, status
        super().__init__(code)


def readonly(path):
    cx = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    cx.row_factory = sqlite3.Row
    return cx


def index_fingerprint(db):
    """SHA256 of UTF-8 compact JSON lines, sources then page content hashes.

    Caller holds a read transaction. Shared wire contract with the importer.
    """
    digest = hashlib.sha256()
    for row in db.execute("SELECT id,slug,num_pages FROM sources ORDER BY id"):
        digest.update((json.dumps(["source", *row], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    previous = None
    for sid, page, md in db.execute("SELECT source_id,page_index,markdown FROM pages ORDER BY source_id,page_index"):
        if (sid, page) == previous or not isinstance(md, str):
            raise VectorError()
        previous = (sid, page)
        item = ["page", sid, page, hashlib.sha256(md.encode("utf-8")).hexdigest()]
        digest.update((json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    return digest.hexdigest()


def _signature(path):
    p = Path(path)
    st = p.stat()
    wal = Path(str(p) + "-wal")
    ws = wal.stat() if wal.exists() else None
    return (str(p.resolve()), st.st_ino, st.st_size, st.st_mtime_ns,
            None if ws is None else (ws.st_size, ws.st_mtime_ns))


def normalize(value):
    import numpy as np
    try:
        with np.errstate(over="ignore", invalid="ignore"):
            arr = np.asarray(value, dtype=np.float32)
        if arr.shape != (DIMENSION,) or not np.isfinite(arr).all():
            raise ValueError
        arr64 = arr.astype(np.float64)
        norm = float(np.linalg.norm(arr64))
        if norm <= 0 or not np.isfinite(norm):
            raise ValueError
        arr = np.ascontiguousarray(arr64 / norm, dtype=np.float32)
        result_norm = float(np.linalg.norm(arr.astype(np.float64)))
        if (not np.isfinite(arr).all() or result_norm <= 0
                or not np.isclose(result_norm, 1.0, rtol=1e-6, atol=1e-7)):
            raise ValueError
        arr.setflags(write=False)
        return arr
    except (TypeError, ValueError, OverflowError):
        raise VectorError("vector_invalid_embedding", 502) from None


@dataclass(frozen=True)
class Snapshot:
    matrix: object
    rows: tuple
    corpus_id: str
    partial_coverage: bool
    signature: tuple
    model: str = MODEL

    def candidates(self, source_id=None, allowed_pages=None):
        return tuple(i for i, row in enumerate(self.rows)
                     if (source_id is None or row["source_id"] == source_id)
                     and (allowed_pages is None or (row["source_id"], row["page_index"]) in allowed_pages))

    def compute_scores(self, query):
        scores = self.matrix @ normalize(query)
        scores.setflags(write=False)
        return scores

    def search(self, query, limit=20, candidates=None):
        ids = self.candidates() if candidates is None else tuple(candidates)
        if not ids:
            return []
        return self.search_scores(self.compute_scores(query), limit, ids)

    def search_scores(self, scores, limit=20, candidates=None):
        """Rank scores from this snapshot, reusing one dot product across scopes."""
        import numpy as np
        ids = self.candidates() if candidates is None else tuple(candidates)
        if not ids:
            return []
        order = sorted(ids, key=lambda i: (-float(scores[i]), self.rows[i]["chunk_id"]))
        seen, hits = set(), []
        for i in order:
            row = self.rows[i]
            key = (row["source_id"], row["page_index"])
            if key in seen:
                continue
            seen.add(key)
            hits.append(dict(chunk_id=row["chunk_id"], source_id=key[0], page_index=key[1],
                             source_title=row["source_title"], mapping_method=row["mapping_method"],
                             snippet=html.escape(row["content"][:700]),
                             cosine_score=float(np.clip(scores[i], -1, 1))))
            if len(hits) >= limit:
                break
        return hits


class VectorStore:
    def __init__(self):
        self._lock = threading.Lock()
        self._snapshot = None

    def get(self):
        if not config.VECTOR_SEARCH_ENABLED:
            raise VectorError("vector_disabled")
        try:
            with self._lock:
                for _ in range(3):
                    sig = (_signature(config.VECTOR_DB_PATH), _signature(config.DB_PATH))
                    if self._snapshot is not None and self._snapshot.signature == sig:
                        return self._snapshot
                    try:
                        snapshot = self._load(sig)
                    except VectorError:
                        if sig != (_signature(config.VECTOR_DB_PATH), _signature(config.DB_PATH)):
                            continue
                        raise
                    if sig == (_signature(config.VECTOR_DB_PATH), _signature(config.DB_PATH)):
                        self._snapshot = snapshot
                        return snapshot
                raise VectorError("vector_index_changing")
        except FileNotFoundError:
            raise VectorError("vector_index_absent") from None
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError):
            raise VectorError() from None

    def _load(self, sig):
        import numpy as np
        index = readonly(config.DB_PATH)
        cx = None
        try:
            cx = readonly(config.VECTOR_DB_PATH)
            index.execute("BEGIN")
            cx.execute("BEGIN")
            meta = dict(cx.execute("SELECT key,value FROM meta"))
            if any(not isinstance(k, str) or not isinstance(v, str) for k, v in meta.items()):
                raise VectorError()
            if (meta.get("schema_version") != "1" or meta.get("dtype") != "<f4"
                    or meta.get("model") != MODEL or meta.get("dimension") != str(DIMENSION)
                    or not meta.get("corpus_id")):
                raise VectorError("vector_index_incompatible")
            if meta.get("index_fingerprint") != index_fingerprint(index):
                raise VectorError("vector_index_stale")
            sources = {r["id"]: dict(r) for r in index.execute("SELECT id,slug,title FROM sources")}
            pages = {(r[0], r[1]) for r in index.execute("SELECT source_id,page_index FROM pages")}
            count = cx.execute("SELECT count(*) FROM chunks WHERE mapping_status='mapped' AND embedding IS NOT NULL").fetchone()[0]
            if not count:
                raise VectorError("vector_index_empty")
            matrix = np.empty((count, DIMENSION), dtype=np.float32)
            rows = []
            for i, r in enumerate(cx.execute("SELECT * FROM chunks WHERE mapping_status='mapped' AND embedding IS NOT NULL ORDER BY chunk_id")):
                row = dict(r)
                source = sources.get(row["source_id"])
                if (type(row["chunk_id"]) is not int or not source or source["slug"] != row["source_slug"]
                        or type(row["page_index"]) is not int or row["page_index"] < 0
                        or (row["source_id"], row["page_index"]) not in pages
                        or not isinstance(row["content"], str) or not row["content"].strip()
                        or not isinstance(row["embedding"], bytes) or len(row["embedding"]) != DIMENSION * 4):
                    raise VectorError()
                try:
                    matrix[i] = normalize(np.frombuffer(row.pop("embedding"), dtype="<f4"))
                except VectorError:
                    raise VectorError() from None
                row["source_title"] = source["title"]
                rows.append(MappingProxyType(row))
            matrix.setflags(write=False)
            report = json.loads(meta.get("report", "{}"))
            if not isinstance(report, dict):
                raise VectorError()
            partial = meta.get("partial_coverage", "false").lower() in ("1", "true") or bool(report.get("partial_coverage", False))
            return Snapshot(matrix, tuple(rows), meta["corpus_id"], partial, sig)
        finally:
            if cx is not None:
                cx.close()
            index.close()


store = VectorStore()
