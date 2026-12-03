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
    monkeypatch.setattr(config, "RERANK_ENABLED", False)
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


def test_expanded_recovers_bird_page_outside_wrong_swine_scope(setup_refinement, monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings,"embed_query",lambda msg,**kw: (calls.append(msg) or unit()))
    with closing(ontology_db(setup_refinement)) as db:
        text = "Quarantine new poultry birds before joining the flock; observe health."
        db.execute("UPDATE pages SET markdown=? WHERE source_id=9 AND page_index=0",(text,))
        db.execute("UPDATE pages_fts SET markdown=? WHERE source_id=9 AND page_index=0",(text,))
        # Snapshot's corpus fingerprint must match this test's deliberate text change.
        db.commit()
        from app.vectors import index_fingerprint
        fp = index_fingerprint(db)
        with sqlite3.connect(setup_refinement[1]) as vc:
            vc.execute("UPDATE meta SET value=? WHERE key='index_fingerprint'",(fp,))
        result,warnings = refinement.refine(db,[row()],"quarantine poultry","Карантин новых кур",[],expand=True)
    assert len(calls)==1 and warnings==[]
    assert result[0].source_id==9 and result[0].page_index==0
    assert result[0].origin=="fulltext"


def test_expanded_keeps_multiple_pages_and_no_duplicate_embedding(setup_refinement,monkeypatch):
    calls=[]
    monkeypatch.setattr(embeddings,"embed_query",lambda msg,**kw:(calls.append(msg) or unit()))
    with closing(ontology_db(setup_refinement)) as db:
        result,warnings=refinement.refine(db,[row(),row()],"синоним","question",[],expand=True)
    assert len(calls)==1 and warnings==[]
    keys=[(h.source_id,h.page_index) for h in result]
    assert len(keys)==len(set(keys)) and len(keys)>1 and len(keys)<=10
    assert sum(h.source_id==7 and 0<=h.page_index<5 for h in result)>1


def test_expanded_full_pool_preserves_global_bird_candidate(setup_refinement,monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(embeddings,"embed_query",lambda *a,**kw:unit())
    snapshot_rows=[dict(source_id=7,page_index=i) for i in range(50)] + [dict(source_id=9,page_index=0)]
    def search(scores,limit,ids):
        # Bird is global rank17, after all per-chapter candidates in old pooling.
        rows=[dict(source_id=7,page_index=i,source_title="Свиньи",snippet="text",score=.8,cosine_score=.8,chunk_id=i) for i in range(50)]
        rows.insert(16,dict(source_id=9,page_index=0,source_title="Птицы",snippet="text",score=.8,cosine_score=.8,chunk_id=100))
        eligible={(snapshot_rows[i]['source_id'],snapshot_rows[i]['page_index']) for i in ids}
        return [r for r in rows if (r['source_id'],r['page_index']) in eligible][:limit]
    snapshot=SimpleNamespace(rows=snapshot_rows,model="test",compute_scores=lambda q:None,
                             candidates=lambda **kw:tuple(range(51)),search_scores=search)
    monkeypatch.setattr(refinement,"store",SimpleNamespace(get=lambda:snapshot))
    monkeypatch.setattr(refinement,"_allowed_pages",lambda db,mapped:mapped)
    monkeypatch.setattr(refinement,"_intent_fts",lambda db,k,m,s,limit:[hit((s[1] or 0)+i) for i in range(min(limit,3))])
    sizes=[]; original=refinement.rrf
    def count(fts,vector):
        sizes.append(len(fts)+len(vector))
        return original(fts,vector)
    monkeypatch.setattr(refinement,"rrf",count)
    with closing(ontology_db(setup_refinement)) as db:
        result,_=refinement.refine(db,[row(i*5) for i in range(8)],"карантин","Карантин кур",[],expand=True)
    assert max(sizes)<=80
    assert result[0].source_id==9 and result[0].page_index==0


def test_expanded_fts_survives_embedding_failure(setup_refinement,monkeypatch):
    def failed(*a,**kw):raise VectorError("embedding_network_error")
    monkeypatch.setattr(embeddings,"embed_query",failed)
    with closing(ontology_db(setup_refinement)) as db:
        result,warnings=refinement.refine(db,[row()],"термин","question",[],expand=True)
    assert result and warnings==["embedding_network_error"]
    assert result[0].retrieval_method=="fts"


def test_expanded_gate_empty_is_not_replaced_by_baseline(setup_refinement,monkeypatch):
    from app import relevance
    monkeypatch.setattr(config,"RERANK_ENABLED",True)
    monkeypatch.setattr(embeddings,"embed_query",lambda *a,**kw:unit())
    monkeypatch.setattr(relevance,"select",lambda db,msg,hits:([],[]))
    with closing(ontology_db(setup_refinement)) as db:
        result,warnings=refinement.refine(db,[row()],"термин","question",[hit(2)],expand=True)
    assert result==[] and warnings==[]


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
