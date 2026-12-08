"""Bounded full-question reranking; scores are model-specific, not probabilities."""
import math
import re

from . import config, reranking
from .query_focus import extract
from . import retrieval_trace as trace
import hashlib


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
        ordered=sorted((h for h in pool if h.precise is not False
                       and texts.get((h.source_id,h.page_index))), key=priority)
        candidates=ordered[:config.RERANK_MAX_DOCUMENTS]
        trace.record("rerank_selection", incoming=trace.hit_ids(pool), ordered=trace.hit_ids(ordered),
                     selected=trace.hit_ids(candidates), max_documents=config.RERANK_MAX_DOCUMENTS)
        documents=[]; evidence=[]; eligible=[]; omitted=[]; remaining=config.RERANK_MAX_TOTAL_CHARS
        for position,h in enumerate(candidates):
            body=texts.get((h.source_id,h.page_index),"")
            if not body or h.precise is False:
                continue
            # Titles aid context but cannot replace evidence from the source page.
            title=(h.source_title or "")[:160]
            size=min(config.RERANK_MAX_DOCUMENT_CHARS,remaining)
            if size<300:
                omitted.extend(dict(source_id=item.source_id, page_index=item.page_index,
                                    reason="total_char_budget") for item in candidates[position:])
                break
            excerpt=passage(body,question,size-len(title)-1)
            if not excerpt:
                omitted.append(dict(source_id=h.source_id, page_index=h.page_index, reason="empty_excerpt"))
                continue
            document=(title+"\n"+excerpt)[:size]
            remaining-=len(document)
            documents.append(document);evidence.append(excerpt);eligible.append(h)
        if not documents:
            return [], []
        if trace.active():
            trace.record("rerank_documents", documents=[dict(source_id=h.source_id, page_index=h.page_index,
                document_index=i, text=doc, sha256=hashlib.sha256(doc.encode()).hexdigest())
                for i,(h,doc) in enumerate(zip(eligible,documents))],
                omitted=omitted, total_chars=sum(map(len,documents)))
        ranking=reranking.rank(question,documents)
        trace.record("rerank_scores", threshold=config.RERANK_MIN_SCORE, results=[
            dict(document_index=i, source_id=eligible[i].source_id, page_index=eligible[i].page_index,
                 score=score, kept=score>=config.RERANK_MIN_SCORE) for i,score in ranking])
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
        trace.record("rerank_order", hits=trace.hit_ids([h for h,_ in chosen]))
        return [h for h,_ in chosen], focus.warnings([text for _,text in chosen[:3]]) if chosen else []
    except reranking.RerankError as exc:
        return hits, [exc.code]
