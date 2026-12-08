"""Private diagnostics must be optional, isolated and harmless to retrieval."""
import json
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import multiprocessing
from pathlib import Path

import pytest

from app import config, retrieval_trace as trace


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(trace, "_DATA_ROOT", tmp_path)
    monkeypatch.setattr(config, "RETRIEVAL_TRACE_ENABLED", True)
    return tmp_path / "retrieval-traces"


def traces(root):
    return [json.loads(p.read_text(encoding="utf-8")) for p in root.glob("*.json")]


def test_off_makes_no_files_or_events(monkeypatch, isolated):
    monkeypatch.setattr(config, "RETRIEVAL_TRACE_ENABLED", False)
    with trace.capture("question", "hybrid"):
        assert not trace.active()
        trace.record("keywords", keywords="word")
    assert not isolated.exists()


def test_private_hash_and_redaction(monkeypatch, isolated):
    key = "actual-private-key-1234567"
    monkeypatch.setattr(config, "LLM_API_KEY", key)
    embedding_key = "separate-embedding-credential-987654"
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", embedding_key)
    with trace.capture("private question", "hybrid"):
        trace.record("rerank_documents", text=key + " " + embedding_key + " https://example.test/a?X-Amz-Signature=private",
                     authorization="Bearer something-private", score=float("nan"))
    item, = traces(isolated)
    content = json.dumps(item)
    assert key not in content and "something-private" not in content and "X-Amz-Signature" not in content
    assert embedding_key not in content
    assert "private question" not in content
    assert item["query_sha256"] == hashlib.sha256(b"private question").hexdigest()
    assert item["redacted"] and item["events"][0]["score"] is None
    assert item["status"] == "complete"


def test_errors_keep_only_class_not_exception_message(isolated):
    with pytest.raises(ValueError):
        with trace.capture("q", "hybrid"):
            raise ValueError("a credential or filesystem path")
    item, = traces(isolated)
    assert item["status"] == "error" and item["error_type"] == "ValueError"
    assert "credential" not in json.dumps(item)
    assert not trace.active()


def test_concurrent_contexts_do_not_mix(isolated):
    def request(number):
        with trace.capture(str(number), "hybrid"):
            trace.record("keywords", number=number)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(request, range(8)))
    items = traces(isolated)
    assert len(items) == 8
    assert {x["events"][0]["number"] for x in items} == set(range(8))
    assert len({x["trace_id"] for x in items}) == 8


def test_event_size_caps_and_unavailable_directory_do_not_break_results(monkeypatch, isolated):
    monkeypatch.setattr(trace, "_MAX_EVENTS", 2)
    with trace.capture("q", "hybrid"):
        for _ in range(5):trace.record("event", text="x"*10000)
    item, = traces(isolated)
    assert len(item["events"]) == 2 and item["dropped_events"] == 3
    assert len(item["events"][0]["text"]) == 2400
    monkeypatch.setattr(trace, "_write", lambda *a: (_ for _ in ()).throw(OSError("private path")))
    result = []
    with trace.capture("q", "hybrid"):
        result.append("search result")
    assert result == ["search result"]


def test_rerank_trace_matches_documents_scores_and_gating(monkeypatch, isolated):
    from app import relevance
    from app.schemas import SearchHit
    monkeypatch.setattr(config, "RERANK_MIN_SCORE", .2)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE pages(source_id,page_index,markdown)")
    db.executemany("INSERT INTO pages VALUES(1,?,?)", [(0,"Clinical diagnosis in birds."),(1,"Prevention in birds.")])
    hits=[SearchHit(type="page",source_id=1,page_index=i,precise=True) for i in range(2)]
    seen=[]
    def rank(q,docs):
        seen.extend(docs)
        return [(0,.9),(1,.1)]
    monkeypatch.setattr(relevance.reranking,"rank",rank)
    with trace.capture("diagnosis", "hybrid"):
        result,_ = relevance.select(db,"diagnosis",hits)
    item, = traces(isolated)
    events={e["stage"]:e for e in item["events"]}
    assert [d["text"] for d in events["rerank_documents"]["documents"]] == seen
    assert [r["kept"] for r in events["rerank_scores"]["results"]] == [True,False]
    assert len(result)==1 and result[0].page_index==0
    assert not trace.active()


def _limited_process(data_root):
    trace._DATA_ROOT = Path(data_root)
    trace._MAX_FILES = 1
    config.RETRIEVAL_TRACE_ENABLED = True
    with trace.capture("parallel q", "hybrid"):
        trace.record("event", value=1)


def test_file_cap_is_atomic_between_processes(monkeypatch, isolated):
    context = multiprocessing.get_context("spawn")
    processes = [context.Process(target=_limited_process, args=(str(isolated.parent),)) for _ in range(4)]
    for process in processes:process.start()
    for process in processes:
        process.join(20)
        assert process.exitcode == 0
    assert len(list(isolated.glob("*.json"))) == 1


def test_byte_and_file_caps(monkeypatch, isolated):
    monkeypatch.setattr(trace, "_MAX_BYTES", 900)
    with trace.capture("q", "hybrid"):
        for i in range(4):trace.record("event", text="x"*500, number=i)
    path, = list(isolated.glob("*.json"))
    assert path.stat().st_size <= 900
    assert json.loads(path.read_text())["dropped_events"] > 0
    monkeypatch.setattr(trace, "_MAX_FILES", 1)
    with trace.capture("next", "hybrid"):pass
    assert len(list(isolated.glob("*.json"))) == 1


def test_real_ontology_wrapper_trace_parity_and_usage_reset(monkeypatch, isolated):
    from app.routers import chat
    from app import relevance, vector_refinement, reranking
    from app.schemas import ChatUsage, SearchHit
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE pages(source_id,page_index,markdown)")
    db.executemany("INSERT INTO pages VALUES(1,?,?)", [(0,"Clinical diagnosis."),(1,"Prevention.")])
    baseline=[SearchHit(type="page",source_id=1,page_index=i,precise=True) for i in range(2)]
    monkeypatch.setattr(chat,"_extract_keywords",lambda *a:"diagnosis")
    monkeypatch.setattr(chat,"_lookup_ontology",lambda *a:[])
    monkeypatch.setattr(chat,"refine_ontology_hits",lambda *a:[])
    monkeypatch.setattr(chat,"fulltext_fallback_hits",lambda *a,**k:baseline)
    monkeypatch.setattr(config,"RERANK_MIN_SCORE",.2)
    def rank(*a):
        reranking._usage.set(dict(attempt_id="test-attempt",reported_total_tokens=123))
        return [(0,.9),(1,.1)]
    monkeypatch.setattr(reranking,"rank",rank)
    monkeypatch.setattr(vector_refinement,"refine",lambda db,rows,keywords,q,hits,**k:relevance.select(db,q,hits))
    def run(enabled):
        monkeypatch.setattr(config,"RETRIEVAL_TRACE_ENABLED",enabled)
        output={}
        chat._run_ontology(db,"diagnosis",[],ChatUsage(),output,[],hybrid=True)
        return [h.model_dump() for h in output.values()]
    assert run(False) == run(True)
    item, = traces(isolated)
    final = next(e for e in item["events"] if e["stage"]=="final_results")
    assert [(h["source_id"],h["page_index"]) for h in final["hits"]] == [(1,0)]
    assert next(e for e in item["events"] if e["stage"]=="rerank_usage")["reported_total_tokens"]==123
    monkeypatch.setattr(vector_refinement,"refine",lambda db,rows,keywords,q,hits,**k:(hits,[]))
    run(True)
    assert reranking.last_usage() is None
    items = traces(isolated)
    assert len(items)==2 and sum(any(e["stage"]=="rerank_usage" for e in x["events"]) for x in items)==1
