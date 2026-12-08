"""Bounded full-question reranking; scores are model-specific, not probabilities."""
import math
import re

from . import config, reranking
from .query_focus import extract


def passage(markdown, question, limit):
    """Bounded verbatim evidence, possibly several nonadjacent body excerpts.

    Keep the public signature used by retrieval.py. Ellipses explicitly mark
    omitted source text; no generated answers or implied medical connections.
    """
    if limit <= 0:
        return ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown or "")
    # Keep reference boundaries before whitespace normalization.
    from .query_focus import body_evidence
    text = body_evidence(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    focus = extract(question)

    def windows(size):
        offsets = set(range(0, max(1, len(text)-size+1), max(1, size//2)))
        offsets.add(max(0, len(text)-size))
        return [(offset, text[offset:offset+size]) for offset in sorted(offsets)]

    best = max(windows(limit), key=lambda item: (focus.window_score(item[1]), -item[0]))[1]
    if limit < 300:
        return best
    separator = " [...] "
    size = (limit - 2*len(separator)) // 3
    candidates = windows(size)
    selected, covered = [], frozenset()
    for _ in range(3):
        available = [(offset, fragment) for offset, fragment in candidates
                     if all(offset+len(fragment) <= start or start+len(chunk) <= offset
                            for start, chunk in selected)]
        if not available:
            break
        def gain(item):
            new = focus.features(item[1]) - covered
            weights = {"topic": 5, "bird": 3, "aspect": 2}
            return (sum(weights[kind] for kind, _ in new), focus.window_score(item[1]), -item[0])
        picked = max(available, key=gain)
        if not (focus.features(picked[1]) - covered):
            break
        selected.append(picked)
        covered |= focus.features(picked[1])
    combined = separator.join(fragment for _, fragment in sorted(selected))
    return combined if focus.window_score(combined) > focus.window_score(best) else best


def select(db, question, hits):
    if not hits:
        return [], []
    try:
        if not math.isfinite(config.RERANK_MIN_SCORE) or not 0<=config.RERANK_MIN_SCORE<=1:
            raise reranking.RerankError("rerank_configuration_invalid")
        # Inspect the existing bounded fusion pool locally before the model's
        # 24-document cap; an explicit focus at rank 25 must still get a chance.
        pool=hits[:max(80, config.RERANK_MAX_DOCUMENTS)]
        focus=extract(question)
        keys=list(dict.fromkeys((h.source_id,h.page_index) for h in pool
                                if type(h.source_id) is int and type(h.page_index) is int))
        texts={}
        if keys:
            placeholders=",".join("(?,?)" for _ in keys)
            for sid,page,md in db.execute("SELECT source_id,page_index,markdown FROM pages "
                                          f"WHERE (source_id,page_index) IN (VALUES {placeholders})",
                                          [v for k in keys for v in k]):
                texts[sid,page]=md
        def priority(h):
            body=texts.get((h.source_id,h.page_index),"") or ""
            coverage=len(focus.features(body)) if len(focus.aspects)>1 else 0
            return (*focus.priority(body), -coverage)
        candidates=sorted((h for h in pool if h.precise is not False
                           and texts.get((h.source_id,h.page_index))), key=priority)[:config.RERANK_MAX_DOCUMENTS]
        documents=[]; evidence=[]; eligible=[]; remaining=config.RERANK_MAX_TOTAL_CHARS
        for h in candidates:
            body=texts.get((h.source_id,h.page_index),"")
            if not body or h.precise is False:
                continue
            # Titles aid context but cannot replace evidence from the source page.
            title=(h.source_title or "")[:160]
            size=min(config.RERANK_MAX_DOCUMENT_CHARS,remaining)
            if size<300:break
            excerpt=passage(body,question,size-len(title)-1)
            if not excerpt:
                continue
            document=(title+"\n"+excerpt)[:size]
            remaining-=len(document)
            documents.append(document);evidence.append(excerpt);eligible.append(h)
        if not documents:
            return [], []
        ranking=reranking.rank(question,documents)
        chosen=[]
        for index,score in ranking:
            if score<config.RERANK_MIN_SCORE:
                continue
            h=eligible[index].model_copy(deep=True)
            h.rerank_score=score
            h.evidence=evidence[index][:2200]
            chosen.append((h,evidence[index]))
        # A provider score stays a provider score, never a calibrated probability.
        # Focus only reorders survivors; uncertain/differential pages are retained.
        chosen.sort(key=lambda pair: focus.priority(pair[1]))
        return [h for h,_ in chosen], focus.warnings([text for _,text in chosen[:3]]) if chosen else []
    except reranking.RerankError as exc:
        return hits, [exc.code]
