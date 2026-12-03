"""Bounded full-question reranking; scores are model-specific, not probabilities."""
import math
import re

from . import config, reranking
from .search_intent import intent_score


def passage(markdown, question, limit):
    """Keep a deterministic question-matching body window, not just page headers."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown or "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    tokens = {t.casefold()[:6] for t in re.findall(r"[^\W_]+",question) if len(t)>=5}
    candidates=[]
    step=max(1,limit//2)
    for offset in range(0,len(text),step):
        fragment=text[offset:offset+limit]
        lowered=fragment.casefold()
        overlap=sum(t in lowered for t in tokens)
        candidates.append((overlap+2*intent_score(question,fragment),-offset,fragment))
    return max(candidates)[2]


def select(db, question, hits):
    if not hits:
        return [], []
    try:
        if not math.isfinite(config.RERANK_MIN_SCORE) or not 0<=config.RERANK_MIN_SCORE<=1:
            raise reranking.RerankError("rerank_configuration_invalid")
        candidates=hits[:config.RERANK_MAX_DOCUMENTS]
        keys=list(dict.fromkeys((h.source_id,h.page_index) for h in candidates
                                if type(h.source_id) is int and type(h.page_index) is int))
        texts={}
        if keys:
            placeholders=",".join("(?,?)" for _ in keys)
            for sid,page,md in db.execute("SELECT source_id,page_index,markdown FROM pages "
                                          f"WHERE (source_id,page_index) IN (VALUES {placeholders})",
                                          [v for k in keys for v in k]):
                texts[sid,page]=md
        documents=[]; eligible=[]; remaining=config.RERANK_MAX_TOTAL_CHARS
        for h in candidates:
            body=texts.get((h.source_id,h.page_index),"")
            if not body or h.precise is False:
                continue
            # Titles aid context but cannot replace evidence from the source page.
            title=(h.source_title or "")[:160]
            size=min(config.RERANK_MAX_DOCUMENT_CHARS,remaining)
            if size<300:break
            document=(title+"\n"+passage(body,question,size-len(title)-1))[:size]
            remaining-=len(document)
            documents.append(document);eligible.append(h)
        if not documents:
            return [], []
        ranking=reranking.rank(question,documents)
        chosen=[]
        for index,score in ranking:
            if score<config.RERANK_MIN_SCORE:
                continue
            h=eligible[index].model_copy(deep=True)
            h.rerank_score=score
            chosen.append(h)
        return chosen, []
    except reranking.RerankError as exc:
        return hits, [exc.code]
