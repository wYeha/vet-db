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
    assert result[0].evidence == 'Prevention: cleaning pens and deworming pigs.'
    assert hits()[0].evidence is None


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


@pytest.mark.parametrize("warnings,vector,rerank,focus", [
    (["query_species_unsupported", "query_intent_partial"], False, False, True),
    (["embedding_network_error", "query_focus_partial"], True, False, True),
    (["rerank_budget_exceeded", "vector_index_absent"], True, True, False),
])
def test_history_distinguishes_evidence_gaps_from_provider_failure(monkeypatch, warnings, vector, rerank, focus):
    from app.routers import chat
    from app.schemas import ChatRequest, ChatUsage
    messages = []
    monkeypatch.setattr(chat.history, "create_conversation", lambda title: 1)
    monkeypatch.setattr(chat.history, "add_message", lambda *args, **kw: messages.append(args))
    chat._persist_history(ChatRequest(message="query", mode="hybrid"), "", [], ChatUsage(), warnings)
    saved = messages[-1][2]
    assert (chat._VECTOR_FALLBACK_NOTICE in saved) is vector
    assert (chat._RERANK_FALLBACK_NOTICE in saved) is rerank
    assert (chat._QUERY_FOCUS_NOTICE in saved) is focus


def evidence_db(texts, title="Bird handbook"):
    cx = sqlite3.connect(":memory:")
    cx.execute("CREATE TABLE pages(source_id,page_index,markdown)")
    cx.executemany("INSERT INTO pages VALUES(?,?,?)", [(8, i, text) for i, text in enumerate(texts)])
    candidates = [SearchHit(type="page", source_id=8, page_index=i, source_title=title, precise=True)
                  for i in range(len(texts))]
    return cx, candidates


@pytest.mark.parametrize("score,kept", [
    (0.0, False), (.199999999, False), (.2, True), (.200000001, True), (1.0, True),
])
def test_provider_cutoff_is_inclusive_and_unmodified(monkeypatch, score, kept):
    from app import relevance
    monkeypatch.setattr(config, "RERANK_MIN_SCORE", .2)
    monkeypatch.setattr(relevance.reranking, "rank", lambda *a: [(0, score)])
    cx, baseline = evidence_db(["Salmonella enterica prevention in quail."])
    result, _ = relevance.select(cx, "Salmonella enterica prevention in quail", baseline)
    assert bool(result) is kept
    if kept:
        assert result[0].rerank_score == score
        assert baseline[0].rerank_score is None


def test_focus_reorders_survivors_and_preserves_provider_score(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db([
        "Escherichia coli prevention in quail.",
        "Salmonella enterica prevention in quail.",
        "Differential examination of bacterial diseases in birds.",
    ])
    calls = []
    def rank(question, docs):
        calls.append((question, docs))
        scores = {"Escherichia": .99, "Salmonella": .35, "Differential": .28}
        return sorted([(i, next(v for k, v in scores.items() if k in d)) for i, d in enumerate(docs)],
                      key=lambda pair: -pair[1])
    monkeypatch.setattr(config, "RERANK_MIN_SCORE", .2)
    monkeypatch.setattr(relevance.reranking, "rank", rank)
    result, warnings = relevance.select(cx, "Salmonella enterica prevention in quail", baseline)
    assert [(h.page_index, h.rerank_score) for h in result] == [(1, .35), (0, .99), (2, .28)]
    assert not warnings and len(calls) == 1
    assert calls[0][0] == "Salmonella enterica prevention in quail"
    assert all(h.rerank_score is None for h in baseline)


def test_fine_bird_species_beats_confident_chicken_substitution(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Chicken feeding and nutrition.", "Quail feeding and nutrition."])
    def rank(question, docs):
        return sorted([(i, .99 if "Chicken" in doc else .21) for i, doc in enumerate(docs)],
                      key=lambda pair: -pair[1])
    monkeypatch.setattr(relevance.reranking, "rank", rank)
    result, warnings = relevance.select(cx, "Полноценность кормления перепелов", baseline)
    assert [(h.page_index, h.rerank_score) for h in result] == [(1, .21), (0, .99)]
    assert not warnings


def test_unsupported_focus_keeps_differential_pages_with_notice(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Escherichia coli diagnosis in chickens.", "Differential diagnosis in birds."])
    monkeypatch.setattr(relevance.reranking, "rank", lambda *a: [(0, .99), (1, .3)])
    result, warnings = relevance.select(cx, "Salmonella enterica diagnosis in quail", baseline)
    assert len(result) == 2
    assert set(warnings) == {"query_focus_unsupported", "query_species_unsupported"}


def test_title_alone_cannot_supply_focus_or_species_evidence(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Bacterial diagnosis in poultry."], title="Salmonella enterica in quail")
    monkeypatch.setattr(relevance.reranking, "rank", lambda *a: [(0, .9)])
    result, warnings = relevance.select(cx, "Salmonella enterica diagnosis in quail", baseline)
    assert result and set(warnings) == {"query_focus_unsupported", "query_species_unsupported"}


def test_focus_supported_candidate_below_model_cap_is_considered(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Escherichia coli prevention in chickens."]*30
                              + ["Salmonella enterica prevention in quail."])
    calls = []
    def rank(question, docs):
        calls.append(docs)
        return [(i, .8) for i in range(len(docs))]
    monkeypatch.setattr(relevance.reranking, "rank", rank)
    result, warnings = relevance.select(cx, "Salmonella enterica prevention in quail", baseline)
    assert result[0].page_index == 30
    assert not warnings and len(calls) == 1
    assert len(calls[0]) <= 24 and sum(map(len, calls[0])) <= 44000


def test_russian_english_evidence_does_not_need_latin_name(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Diagnosis and treatment of salmonellosis in quail."])
    monkeypatch.setattr(relevance.reranking, "rank", lambda *a: [(0, .6)])
    result, warnings = relevance.select(cx, "Диагностика и лечение сальмонеллеза у перепелов", baseline)
    assert result and not warnings


def test_partial_multipart_evidence_is_reported_without_answer_synthesis(monkeypatch):
    from app import relevance
    cx, baseline = evidence_db(["Salmonellosis in quail. Compare the clinical signs."])
    monkeypatch.setattr(relevance.reranking, "rank", lambda *a: [(0, .9)])
    question = "Как различить сальмонеллез и колибактериоз и обследовать контактных перепелов?"
    result, warnings = relevance.select(cx, question, baseline)
    assert result and set(warnings) == {"query_focus_partial", "query_intent_partial"}


def test_passage_combines_distant_parts_of_question_within_budget():
    from app.relevance import passage
    parts = ["Salmonella enterica in quail. Diagnosis and examination.",
             "Prevention and quarantine of quail.",
             "Quail feeding and nutrition."]
    text = (" background "*350).join(parts)
    question = "Salmonella enterica diagnosis, prevention and feeding in quail"
    result = passage(text, question, 600)
    assert len(result) <= 600
    assert all(part in result for part in parts)
    assert " [...] " in result
    normalized = " ".join(text.split())
    assert all(chunk in normalized for chunk in result.split(" [...] "))


def test_passage_retains_generic_duration_intensity_and_nutrition():
    from app.relevance import passage
    parts = ["Quail: light duration is discussed here.",
             "Light intensity and brightness are discussed here.",
             "Feeding and nutrition of quail are discussed here."]
    text = (" background "*400).join(parts)
    result = passage(text, "Продолжительность освещения, интенсивность света и кормление перепелов", 700)
    assert len(result) <= 700 and all(part in result for part in parts)


def test_passage_prefers_topic_over_repeated_intent_on_another_disease():
    from app.relevance import passage
    text = "Escherichia coli prevention, prevention and prevention. "*200
    text += "Salmonella enterica prevention in quail."
    result = passage(text, "Salmonella enterica prevention in quail", 400)
    assert "Salmonella enterica prevention in quail." in result


@pytest.mark.parametrize("limit", [0, 1, 50, 299, 300, 1800, 2200])
def test_passage_api_limits_and_determinism(limit):
    from app.relevance import passage
    text = "Background. "*300 + "Salmonella enterica diagnosis and prevention in quail."
    result = passage(text, "Salmonella enterica diagnosis and prevention in quail", limit)
    assert len(result) <= limit
    assert result == passage(text, "Salmonella enterica diagnosis and prevention in quail", limit)


def test_reference_only_focus_does_not_enter_excerpt():
    from app.relevance import passage
    text = "Escherichia coli diagnosis in chickens.\n## References\nSalmonella enterica in quail."
    assert "Salmonella" not in passage(text, "Salmonella enterica in quail", 1800)
