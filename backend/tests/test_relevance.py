import sqlite3

import pytest
from app import config
from app.schemas import SearchHit


def db():
    cx=sqlite3.connect(":memory:")
    cx.execute("CREATE TABLE pages(source_id,page_index,markdown)")
    cx.executemany("INSERT INTO pages VALUES(?,?,?)",[(1,0,"Clinical signs and diagnosis."),(1,1,"Prevention: cleaning pens and deworming pigs.")])
    return cx


def hits():
    return [SearchHit(type="page",source_id=1,page_index=i,source_title="Pigs",precise=True) for i in range(2)]


def test_rerank_orders_and_removes_weak_hits(monkeypatch):
    from app import relevance
    monkeypatch.setattr(config,"RERANK_MIN_SCORE",.2)
    seen=[]
    def rank(q,docs):
        seen.append((q,docs))
        return [(1,.9),(0,.1)]
    monkeypatch.setattr(relevance.reranking,"rank",rank)
    result,warnings=relevance.select(db(),"Prevention for pigs",hits())
    assert not warnings and len(result)==1
    assert result[0].page_index==1 and result[0].rerank_score==.9
    assert 'cleaning pens' in seen[0][1][1]


def test_can_return_empty_without_reattaching_baseline(monkeypatch):
    from app import relevance
    monkeypatch.setattr(config,"RERANK_MIN_SCORE",.2)
    monkeypatch.setattr(relevance.reranking,"rank",lambda *a:[(0,.01),(1,.02)])
    assert relevance.select(db(),"repair car engine",hits()) == ([],[])


def test_failure_returns_baseline_with_notice(monkeypatch):
    from app import relevance
    def fail(*a):raise relevance.reranking.RerankError("rerank_budget_exceeded")
    monkeypatch.setattr(relevance.reranking,"rank",fail)
    baseline=hits()
    result,warnings=relevance.select(db(),"query",baseline)
    assert result is baseline and warnings==["rerank_budget_exceeded"]


def test_skips_annotation_only_and_unavailable_pages(monkeypatch):
    from app import relevance
    monkeypatch.setattr(relevance.reranking,"rank",lambda *a:pytest.fail("no evidence must not spend"))
    baseline=hits()
    for h in baseline:h.precise=False
    assert relevance.select(db(),"query",baseline)==([],[])


def test_body_window_preserves_relevant_tail():
    from app.relevance import passage
    text='irrelevant background '*500+' Prevention quarantine cleaning pens for pigs.'
    result=passage(text,"prevention quarantine pigs",300)
    assert len(result)<=300 and 'quarantine' in result


def test_candidate_and_document_size_bounds(monkeypatch):
    from app import relevance
    cx=db()
    for i in range(2,80):cx.execute("INSERT INTO pages VALUES(?,?,?)",(1,i,"prevention "*900))
    baseline=[SearchHit(type="page",source_id=1,page_index=i,precise=True) for i in range(80)]
    seen=[]
    def rank(q,docs):
        seen.extend(docs)
        return [(i,.8) for i in range(len(docs))]
    monkeypatch.setattr(relevance.reranking,"rank",rank)
    relevance.select(cx,"prevention",baseline)
    assert 0<len(seen)<=24 and max(map(len,seen))<=2200 and sum(map(len,seen))<=44000


def test_history_rerank_warning_is_specific(monkeypatch):
    from app.routers import chat
    from app.schemas import ChatRequest,ChatUsage
    messages=[]
    monkeypatch.setattr(chat.history,"create_conversation",lambda title:1)
    monkeypatch.setattr(chat.history,"add_message",lambda *args,**kw:messages.append(args))
    chat._persist_history(ChatRequest(message="query",mode="hybrid"),"",[],ChatUsage(),["rerank_budget_exceeded"])
    assert chat._RERANK_FALLBACK_NOTICE in messages[-1][2]
    assert chat._VECTOR_FALLBACK_NOTICE not in messages[-1][2]
