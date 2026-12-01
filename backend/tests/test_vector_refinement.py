import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import httpx
import numpy as np
import pytest

from app import config, embeddings, ontology, vector_refinement as refinement
from app.routers import chat
from app.schemas import ChatUsage, SearchHit
from app.vectors import VectorError
from test_vectors import corpus, unit
from test_embeddings import embedding_config, transport


def row(start=1, kind="chapter", title="Глава А"):
    return dict(source_id=7, source_title="Книга", page_index=start, kind=kind,
                chapter_title=title, score=-100, snippet="аннотация")


@pytest.fixture
def setup_refinement(corpus, embedding_config, monkeypatch):
    monkeypatch.setattr(refinement, "store", corpus[2])
    monkeypatch.setattr(config, "VECTOR_MIN_COSINE", .5)
    return corpus


def hit(page, score=0, cosine=None):
    return SearchHit(type="page", source_id=7, page_index=page, snippet="text", score=score, cosine_score=cosine)


def test_rrf_uses_ranks_not_incomparable_scores():
    first = refinement.rrf([hit(1, -1e20), hit(2, -1)], [hit(2, cosine=.99), hit(3, cosine=.98)])
    second = refinement.rrf([hit(1, 1e20), hit(2, 1)], [hit(2, cosine=.001), hit(3, cosine=.0001)])
    assert [h.page_index for h in first] == [2, 1, 3] == [h.page_index for h in second]
    assert first[0].retrieval_method == "hybrid" and first[0].score == -1


def test_synonym_in_chapter_one_embedding_and_safe_snippet(setup_refinement, monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings, "embed_query", lambda message, **kw: (calls.append(message) or unit()))
    with closing(ontology_db(setup_refinement)) as db:
        baseline = ontology.refine_ontology_hits(db, [row()], "несуществующий")
        result, warnings = refinement.refine(db, [row()], "несуществующий", "original question", baseline)
    assert calls == ["original question"] and warnings == []
    assert result[0].page_index == 3 and result[0].retrieval_method == "vector"
    assert result[0].precise and result[0].origin == "ontology"
    assert result[0].score == -100 and "&lt;img" in result[0].snippet
    # Existing hits_json serialization preserves additive vector fields.
    assert SearchHit(**json.loads(result[0].model_dump_json())).chunk_id == 3


def ontology_db(corpus):
    db = sqlite3.connect(corpus[0])
    db.row_factory = sqlite3.Row
    return db


@pytest.mark.parametrize("start,kind,title,expected", [(1, "chapter", "Глава А", 3),
    (5, "chapter", "Глава Б", 8), (None, "chapter", "unknown", 3), (None, "book", None, 3)])
def test_scope_page_end_null_book_margin(setup_refinement, monkeypatch, start, kind, title, expected):
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: unit(0, 1) if start == 5 else unit())
    with closing(ontology_db(setup_refinement)) as db:
        result, _ = refinement.refine(db, [row(start, kind, title)], "неизвестное", "question", [])
    assert result[0].page_index == expected


def test_global_fallback_and_threshold(setup_refinement, monkeypatch):
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: unit())
    with closing(ontology_db(setup_refinement)) as db:
        result, _ = refinement.refine(db, [], "неизвестное", "question", [])
        assert result[0].page_index == 3 and all(h.origin == "fulltext" for h in result)
        monkeypatch.setattr(config, "VECTOR_MIN_COSINE", 1.1)
        result, _ = refinement.refine(db, [row()], "неизвестное", "question", [])
        assert result[0].precise is False and result[0].page_index == 1


def test_no_candidates_does_not_embed(setup_refinement, monkeypatch):
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: pytest.fail("unexpected embedding"))
    with closing(ontology_db(setup_refinement)) as db:
        baseline = [hit(20)]
        result, warnings = refinement.refine(db, [row(20)], "термин", "q", baseline)
    assert result is baseline and warnings == []


@pytest.mark.parametrize("code", ["embedding_network_error", "embedding_budget_exceeded", "vector_index_stale"])
def test_graceful_fts_fallback(setup_refinement, monkeypatch, code):
    def failed(*a, **k):
        raise VectorError(code)
    monkeypatch.setattr(embeddings, "embed_query", failed)
    baseline = [hit(2)]
    with closing(ontology_db(setup_refinement)) as db:
        result, warnings = refinement.refine(db, [row()], "термин", "q", baseline)
    assert result is baseline and warnings == [code]


@pytest.mark.parametrize("failure,code", [
    ("network", "embedding_network_error"),
    ("rate_limit", "embedding_provider_rate_limit"),
    ("budget", "embedding_budget_exceeded"),
])
def test_provider_failure_falls_back_without_retry_or_losing_fts(
    setup_refinement, monkeypatch, failure, code,
):
    monkeypatch.setattr(config, "EMBEDDING_DAILY_REQUEST_LIMIT", 1)
    calls = []

    def handle(request):
        calls.append(request)
        if failure == "network":
            raise httpx.ConnectError("sensitive provider details", request=request)
        return httpx.Response(429, text="sensitive provider details")

    transport(monkeypatch, handle)
    if failure == "budget":
        embeddings.reserve(1)
    with closing(ontology_db(setup_refinement)) as db:
        baseline = ontology.refine_ontology_hits(db, [row()], "термин")
        before = [h.model_dump() for h in baseline]
        assert baseline and baseline[0].precise
        result, warnings = refinement.refine(db, [row()], "термин", "original question", baseline)
        assert result is baseline and warnings == [code]
        # A failed attempt remains reserved, so the next request fails before HTTP.
        again, next_warnings = refinement.refine(db, [row()], "термин", "original question", baseline)
        assert again is baseline and next_warnings == ["embedding_budget_exceeded"]
    assert [h.model_dump() for h in baseline] == before
    assert len(calls) == (0 if failure == "budget" else 1)
    assert not embeddings._cache


def test_chat_default_false_and_env_opt_in(setup_refinement, monkeypatch):
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)
    monkeypatch.setattr(chat, "_lookup_ontology", lambda *a: [row()])
    keywords = []
    monkeypatch.setattr(chat, "_extract_keywords", lambda message, usage: (keywords.append(message) or "термин"))
    calls = []
    monkeypatch.setattr(embeddings, "embed_query", lambda message, **kw: (calls.append(message) or unit()))
    with closing(ontology_db(setup_refinement)) as db:
        collected = {}
        assert chat._run_ontology(db, "свиньи вопрос", [], ChatUsage(), collected) == ""
        assert not calls and len(keywords) == 1
        old = [h.page_index for h in collected.values()]
        monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", True)
        collected = {}
        chat._run_ontology(db, "свиньи вопрос", [], ChatUsage(), collected, [])
        assert calls == ["свиньи вопрос"] and len(keywords) == 2
        assert old == [2] and list(collected.values())[0].origin == "ontology"


def test_unknown_source_does_not_become_global_search(setup_refinement, monkeypatch):
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: pytest.fail("unexpected embedding"))
    unknown = row()
    unknown["source_id"] = None
    with closing(ontology_db(setup_refinement)) as db:
        result, warnings = refinement.refine(db, [unknown], "термин", "q", [])
    assert result == [] and warnings == []


def test_bibliography_excluded_before_paid_query(setup_refinement, monkeypatch):
    from app.vectors import index_fingerprint
    bibliography = "\n".join(f"Author, A. ({2000+i}). A long reference publication title." for i in range(4))
    assert ontology._is_bibliography(bibliography)
    with closing(ontology_db(setup_refinement)) as db, db:
        db.execute("UPDATE pages SET markdown=?", (bibliography,))
        fingerprint = index_fingerprint(db)
    with closing(sqlite3.connect(setup_refinement[1])) as cx, cx:
        cx.execute("UPDATE meta SET value=? WHERE key='index_fingerprint'", (fingerprint,))
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: pytest.fail("unexpected embedding"))
    with closing(ontology_db(setup_refinement)) as db:
        result, _ = refinement.refine(db, [], "термин", "q", [])
    assert result == []


def test_multiple_chapters_reuse_one_matrix_multiplication(setup_refinement, monkeypatch):
    snapshot = setup_refinement[2].get()
    products = []
    class CountingMatrix:
        def __matmul__(self, query):
            products.append(query.copy())
            return snapshot.matrix @ query
    counted = replace(snapshot, matrix=CountingMatrix())
    monkeypatch.setattr(refinement.store, "get", lambda: counted)
    embedding_calls = []
    query = unit(1, 1)
    monkeypatch.setattr(embeddings, "embed_query", lambda message, **kw: (embedding_calls.append(message) or query))
    rows = [row(), row(5, title="Глава Б"), row(None, "book", None)]
    with closing(ontology_db(setup_refinement)) as db:
        result, warnings = refinement.refine(db, rows, "неизвестное", "question", [])
    assert not warnings and embedding_calls == ["question"] and len(products) == 1
    assert [hit.page_index for hit in result] == [0, 8]
    expected_first = snapshot.search(query, 50, snapshot.candidates(allowed_pages={(7, 0), (7, 3)}))[0]
    assert result[0].chunk_id == expected_first["chunk_id"]
    assert result[0].cosine_score == expected_first["cosine_score"]
    assert [hit.title for hit in result] == ["Глава А", "Глава Б"]


@pytest.mark.parametrize("rows,expected", [
    ([row()], {(7, 0), (7, 3)}),
    ([row(), row(5, title="Глава Б"), row()], {(7, 0), (7, 3), (7, 8)}),
    ([], {(7, 0), (7, 3), (7, 8), (9, 0)}),
    ([row(20)], set()),
])
def test_refinement_reads_only_mapped_pages_in_scopes(setup_refinement, monkeypatch, rows, expected):
    reads, statements = [], []
    def record(cursor, values):
        result = sqlite3.Row(cursor, values)
        if result.keys() == ["source_id", "page_index", "markdown"]:
            reads.append((result["source_id"], result["page_index"]))
        return result
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **kw: unit())
    with closing(ontology_db(setup_refinement)) as db:
        db.row_factory = record
        db.set_trace_callback(statements.append)
        _, warnings = refinement.refine(db, rows, "неизвестное", "question", [])
    assert warnings == [] and set(reads) == expected
    assert len(reads) == len(expected)
    selects = [sql for sql in statements if sql.startswith("SELECT source_id,page_index,markdown FROM pages")]
    assert len(selects) == bool(expected)
    assert all("WHERE" in sql for sql in selects)


def test_mapped_page_reads_are_batched_not_per_page():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE pages(source_id INTEGER,page_index INTEGER,markdown TEXT)")
        db.executemany("INSERT INTO pages VALUES(?,?,?)", ((7, i, "body") for i in range(1200)))
        mapped = {(7, i) for i in range(901)}
        statements = []
        db.set_trace_callback(statements.append)
        assert refinement._allowed_pages(db, mapped) == mapped
    assert len(statements) == 3
    assert all("WHERE (source_id,page_index) IN" in sql for sql in statements)
