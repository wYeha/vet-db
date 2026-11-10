"""Synthetic corpus tests; no production DB, dotenv, or network is needed."""
import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import concurrent.futures
from contextlib import closing
import hashlib
import json
import math
import shutil
import sqlite3

import numpy as np
import pytest

from app import config, vectors


def unit(a=1, b=0):
    v = np.zeros(2560, dtype="<f4")
    v[:2] = [a, b]
    return v


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    index, artifact = tmp_path / "index.db", tmp_path / "vectors.db"
    with closing(sqlite3.connect(index)) as cx, cx:
        cx.executescript("""
        CREATE TABLE sources(id INTEGER PRIMARY KEY,slug TEXT,title TEXT,num_pages INTEGER,description TEXT);
        CREATE TABLE pages(source_id INTEGER,page_index INTEGER,markdown TEXT);
        CREATE VIRTUAL TABLE pages_fts USING fts5(markdown,source_id UNINDEXED,page_index UNINDEXED,source_title UNINDEXED);
        CREATE VIRTUAL TABLE ontology_fts USING fts5(summary,chapter_title,source_id UNINDEXED,page_index UNINDEXED,kind UNINDEXED,page_end UNINDEXED);
        INSERT INTO sources VALUES(7,'book','Свиньи: свиноводство',9,''),(9,'article','Птицы: птицеводство',2,'');
        INSERT INTO ontology_fts VALUES('термин','Глава А',7,1,'chapter',4);
        INSERT INTO ontology_fts VALUES('другая','Глава Б',7,5,'chapter',9);
        """)
        for sid, total in ((7, 9), (9, 2)):
            for page in range(total):
                text = "термин целевая страница" if page == 2 else "синоним другой текст"
                cx.execute("INSERT INTO pages VALUES(?,?,?)", (sid, page, text))
                cx.execute("INSERT INTO pages_fts VALUES(?,?,?,?)", (text, sid, page, "Книга"))
        fp = vectors.index_fingerprint(cx)
    with closing(sqlite3.connect(artifact)) as cx, cx:
        cx.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE chunks(chunk_id INTEGER PRIMARY KEY,source_document_id INTEGER,content TEXT,
          chunk_number INTEGER,raw_page_number INTEGER,source_id INTEGER,source_slug TEXT,page_index INTEGER,
          mapping_status TEXT,mapping_method TEXT,mapping_evidence TEXT,embedding BLOB);
        """)
        cx.executemany("INSERT INTO meta VALUES(?,?)", {
            "schema_version": "1", "model": vectors.MODEL, "dimension": "2560", "dtype": "<f4",
            "corpus_id": "synthetic-v1", "index_fingerprint": fp, "partial_coverage": "true",
        }.items())
        rows = [(1, 7, "book", 0, unit(3, 4)), (2, 7, "book", 0, unit(6, 8)),
                (3, 7, "book", 3, unit(1, 0)), (4, 9, "article", 0, unit(-1, 0)),
                (5, 7, "book", 8, unit(0, 1))]
        for chunk, sid, slug, page, vector in rows:
            cx.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (chunk, 1, '<img onerror="x"> & real text', chunk, page + 1, sid, slug, page,
                        "mapped", "text_evidence", "{}", vector.tobytes()))
        cx.execute("INSERT INTO chunks VALUES(99,1,'unmapped',1,NULL,NULL,NULL,NULL,'unresolved',NULL,NULL,?)", (unit().tobytes(),))
    monkeypatch.setattr(config, "DB_PATH", str(index))
    monkeypatch.setattr(config, "VECTOR_DB_PATH", str(artifact))
    monkeypatch.setattr(config, "VECTOR_SEARCH_ENABLED", True)
    monkeypatch.setattr(config, "HISTORY_DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(config, "EMBEDDING_BUDGET_DB_PATH", str(tmp_path / "budget.db"))
    return index, artifact, vectors.VectorStore()


def test_cosine_normalizes_and_deduplicates_pages(corpus):
    snapshot = corpus[2].get()
    hits = snapshot.search(unit(), 50)
    assert [h["chunk_id"] for h in hits] == [3, 1, 5, 4]
    assert hits[1]["cosine_score"] == pytest.approx(3 / math.sqrt(3 ** 2 + 4 ** 2))
    assert hits[-1]["cosine_score"] == -1
    assert len(snapshot.search(unit(), 1)) == 1
    assert snapshot.search(unit(), candidates=snapshot.candidates(source_id=123)) == []
    assert snapshot.search(unit(), candidates=snapshot.candidates(source_id=9))[0]["source_id"] == 9
    assert all("<img" not in h["snippet"] and "&lt;img" in h["snippet"] for h in hits)
    assert snapshot.matrix.flags.c_contiguous and not snapshot.matrix.flags.writeable
    with pytest.raises(TypeError):
        snapshot.rows[0]["content"] = "changed"


@pytest.mark.parametrize("value", [unit(0, 0), unit(float("nan")), unit(float("inf")), np.zeros(2559)])
def test_query_validation(value):
    with pytest.raises(vectors.VectorError):
        vectors.normalize(value)


@pytest.mark.parametrize("mutation", [
    "UPDATE meta SET value='wrong' WHERE key='model'",
    "UPDATE meta SET value='1536' WHERE key='dimension'",
    "UPDATE meta SET value='>f4' WHERE key='dtype'",
    "UPDATE chunks SET embedding=X'00000000' WHERE chunk_id=1",
    "UPDATE chunks SET page_index=100 WHERE chunk_id=1",
    "UPDATE chunks SET source_slug='missing' WHERE chunk_id=1",
    "UPDATE chunks SET content='' WHERE chunk_id=1",
])
def test_artifact_validation(corpus, mutation):
    with closing(sqlite3.connect(corpus[1])) as cx, cx:
        cx.execute(mutation)
    with pytest.raises(vectors.VectorError):
        corpus[2].get()


def test_stale_fingerprint(corpus):
    corpus[2].get()
    with closing(sqlite3.connect(corpus[0])) as cx, cx:
        cx.execute("UPDATE pages SET markdown='new text' WHERE page_index=0")
    with pytest.raises(vectors.VectorError, match="stale"):
        corpus[2].get()


def test_atomic_reload_old_snapshot_and_concurrent_readers(corpus):
    store = corpus[2]
    old = store.get()
    replacement = corpus[1].with_name("replacement.db")
    shutil.copyfile(corpus[1], replacement)
    with closing(sqlite3.connect(replacement)) as cx, cx:
        cx.execute("UPDATE meta SET value='new-corpus' WHERE key='corpus_id'")
        cx.execute("UPDATE chunks SET embedding=?,content='new content' WHERE chunk_id=3", (unit(0, 1).tobytes(),))
    os.replace(replacement, corpus[1])
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(lambda _: store.get(), range(20)))
    assert all(s is snapshots[0] for s in snapshots)
    assert snapshots[0].corpus_id == "new-corpus"
    assert old.corpus_id == "synthetic-v1"
    assert old.search(unit(), 1)[0]["chunk_id"] == 3
    assert snapshots[0].search(unit(), 1)[0]["chunk_id"] == 1


def test_fingerprint_wire_contract(corpus):
    # Independently encode the importer wire format, including tagged lines.
    cx = sqlite3.connect(corpus[0])
    digest = hashlib.sha256()
    rows = [["source", *r] for r in cx.execute("SELECT id,slug,num_pages FROM sources ORDER BY id")]
    rows += [["page", sid, page, hashlib.sha256(md.encode()).hexdigest()]
             for sid, page, md in cx.execute("SELECT source_id,page_index,markdown FROM pages ORDER BY source_id,page_index")]
    for row in rows:
        digest.update((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    assert vectors.index_fingerprint(cx) == digest.hexdigest()
    cx.close()


@pytest.mark.parametrize("vector", [unit(0, 0), unit(float("nan")), unit(float("inf"))])
def test_invalid_corpus_vectors_rejected(corpus, vector):
    with closing(sqlite3.connect(corpus[1])) as cx, cx:
        cx.execute("UPDATE chunks SET embedding=? WHERE chunk_id=1", (vector.tobytes(),))
    with pytest.raises(vectors.VectorError, match="index_invalid"):
        corpus[2].get()


def test_loading_race_retries_entire_snapshot(corpus, monkeypatch):
    store = corpus[2]
    load = store._load
    calls = []
    def raced(sig):
        snapshot = load(sig)
        calls.append(snapshot.corpus_id)
        if len(calls) == 1:
            with closing(sqlite3.connect(corpus[1])) as cx, cx:
                cx.execute("UPDATE meta SET value='raced-corpus' WHERE key='corpus_id'")
        return snapshot
    monkeypatch.setattr(store, "_load", raced)
    assert store.get().corpus_id == "raced-corpus"
    assert calls == ["synthetic-v1", "raced-corpus"]


@pytest.mark.parametrize("magnitude", [1e37, -1e37, np.finfo(np.float32).max,
                                      np.nextafter(np.float32(0), np.float32(1))])
def test_normalize_extreme_finite_float32_vectors(magnitude):
    original = np.full(vectors.DIMENSION, magnitude, dtype=np.float32)
    value = vectors.normalize(original)
    assert value.dtype == np.float32 and value.flags.c_contiguous
    assert not value.flags.writeable and np.isfinite(value).all()
    assert np.linalg.norm(value.astype(np.float64)) == pytest.approx(1, abs=1e-7)
    expected = math.copysign(1 / math.sqrt(vectors.DIMENSION), magnitude)
    np.testing.assert_allclose(value, expected, rtol=1e-7)
    np.testing.assert_array_equal(original, np.full(vectors.DIMENSION, magnitude, dtype=np.float32))


def test_loader_normalizes_large_blob_without_zeroing(corpus):
    large = np.full(vectors.DIMENSION, 1e37, dtype="<f4")
    with closing(sqlite3.connect(corpus[1])) as cx, cx:
        cx.execute("UPDATE chunks SET embedding=? WHERE chunk_id=1", (large.tobytes(),))
    snapshot = corpus[2].get()
    assert snapshot.rows[0]["chunk_id"] == 1
    assert np.linalg.norm(snapshot.matrix[0].astype(np.float64)) == pytest.approx(1)
    result = snapshot.search(large, 1)[0]
    assert result["chunk_id"] == 1 and result["cosine_score"] == pytest.approx(1, abs=1e-6)


def test_precomputed_scores_preserve_scoped_ranking(corpus):
    snapshot = corpus[2].get()
    query = unit(4, -3)
    scores = snapshot.compute_scores(query)
    assert not scores.flags.writeable
    for candidates in (snapshot.candidates(), snapshot.candidates(source_id=7),
                       snapshot.candidates(source_id=9), (), (0, 1, 2)):
        for limit in (1, 50):
            assert snapshot.search_scores(scores, limit, candidates) == snapshot.search(query, limit, candidates)
