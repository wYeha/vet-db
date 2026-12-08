"""Opt-in chapter-scoped rank fusion. Errors preserve the caller's FTS hits."""
import sqlite3
import logging

from . import config, embeddings, ontology
from .db import build_match_query, build_or_match_query
from .schemas import SearchHit
from .snippets import safe_snippet
from .vectors import VectorError, store
from .species import detect_query_species, source_species, tier_of
from . import retrieval_trace as trace

log = logging.getLogger("vetai.hybrid")


def rrf(fts, vector):
    """Rank pages with k=60, without comparing BM25 and cosine magnitudes."""
    scores, hits, ranks = {}, {}, {}
    for branch, sequence in enumerate((fts, vector)):
        seen = set()
        for rank, hit in enumerate(sequence, 1):
            key = (hit.source_id, hit.page_index)
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
            ranks.setdefault(key, [None, None])[branch] = rank
            if key not in hits:
                hits[key] = hit.model_copy(deep=True)
            if branch == 1:
                hits[key].cosine_score = hit.cosine_score
                hits[key].chunk_id = hit.chunk_id
    for key, hit in hits.items():
        a, b = ranks[key]
        hit.retrieval_method = "hybrid" if a and b else ("fts" if a else "vector")
    return [hits[key] for key in sorted(hits, key=lambda key: (-scores[key], key))]


def _scope(row, ranges):
    sid = row.get("source_id")
    if sid is None:
        return -1, None, None
    info = ranges.get(sid, {"chapters": [], "num_pages": None})
    chapters, start = info["chapters"], row.get("page_index")
    if row.get("kind") == "book" or start is None:
        return sid, max(0, chapters[0][0] - 1) if chapters else None, None
    end = ontology._end_for(chapters, start, row.get("chapter_title"), info["num_pages"])
    return sid, max(0, start - 1), None if end is None else end + 1


def _within(sid, page, scope):
    source, lo, hi = scope
    return ((source is None or sid == source) and (lo is None or page >= lo)
            and (hi is None or page < hi))


def _fts(db, keywords, scope):
    queries = list(dict.fromkeys(filter(None, (build_match_query(keywords), build_or_match_query(keywords)))))
    hits = []
    for query in queries:
        for row in ontology._page_candidates(db, query, *scope, limit=50):
            if ontology._is_bibliography(row["markdown"]):
                continue
            hits.append(SearchHit(type="page", source_id=row["source_id"], page_index=row["page_index"],
                                  source_title=row["source_title"], snippet=safe_snippet(row["snip"]),
                                  score=row["rank"], precise=True, retrieval_method="fts"))
        if hits:
            break
    return hits


def _allowed_pages(db, mapped):
    """Read only mapped candidate pages, in batches below SQLite's bind limit."""
    pages = sorted(mapped)
    allowed = set()
    for start in range(0, len(pages), 400):
        batch = pages[start:start + 400]
        placeholders = ",".join("(?,?)" for _ in batch)
        args = [value for page in batch for value in page]
        for row in db.execute(
            "SELECT source_id,page_index,markdown FROM pages "
            f"WHERE (source_id,page_index) IN (VALUES {placeholders})", args
        ):
            if not ontology._is_bibliography(row["markdown"]):
                allowed.add((row["source_id"], row["page_index"]))
    return allowed


def refine(db, rows, keywords, message, baseline, *, expand=False):
    """One embedding for the union of eligible scopes; no keyword/model calls."""
    if expand:
        return _expanded(db, rows, keywords, message, baseline)
    try:
        if not embeddings.configured():
            raise VectorError("embedding_not_configured")
        snapshot = store.get()
        ranges = ontology._chapter_ranges(db, {row.get("source_id") for row in rows}) if rows else {}
        scopes = [_scope(row, ranges) for row in rows] if rows else [(None, None, None)]
        # Only real non-bibliographic pages in the selected ranges can spend budget.
        mapped = {(r["source_id"], r["page_index"]) for r in snapshot.rows
                  if any(_within(r["source_id"], r["page_index"], scope) for scope in scopes)}
        allowed = _allowed_pages(db, mapped)
        candidates = snapshot.candidates(allowed_pages=allowed)
        if not candidates:
            return baseline, []
        query = embeddings.embed_query(message, model=snapshot.model)
        scores = snapshot.compute_scores(query)
        results, seen = [], set()
        for i, scope in enumerate(scopes):
            scoped = tuple(j for j in candidates if _within(snapshot.rows[j]["source_id"], snapshot.rows[j]["page_index"], scope))
            vector = [SearchHit(type="page", precise=True, retrieval_method="vector",
                                **{k: v for k, v in h.items() if k != "mapping_method"})
                      for h in snapshot.search_scores(scores, 50, scoped) if h["cosine_score"] >= config.VECTOR_MIN_COSINE]
            fts = _fts(db, keywords, scope) if rows else ontology.fulltext_fallback_hits(db, keywords, limit=50)
            fused = rrf(fts, vector)
            if rows:
                if fused:
                    hit = fused[0]
                    row = rows[i]
                    info = ranges.get(row.get("source_id"), {"chapters": []})
                    hit.title = (ontology._chapter_for_page(info["chapters"], hit.page_index)
                                 if row.get("kind") == "book" or row.get("page_index") is None
                                 else row.get("chapter_title"))
                    hit.score = row.get("score")
                    hit.origin = "ontology"
                    chosen = [hit]
                else:
                    hit = ontology.fallback_hit(rows[i])
                    if keywords.strip() and hit.source_id is not None and hit.page_index is not None:
                        hit.page_index = ontology._shift_fallback_start(db, hit.source_id, hit.page_index)
                    hit.origin = "ontology"
                    chosen = [hit]
            else:
                chosen = fused
                for hit in chosen:
                    hit.origin = "fulltext"
            for hit in chosen:
                key = (hit.source_id, hit.page_index)
                if key not in seen:
                    seen.add(key)
                    results.append(hit)
        return results, []
    except VectorError as exc:
        return baseline, [exc.code]
    except sqlite3.Error:
        return baseline, ["vector_refinement_unavailable"]


def _intent_fts(db, keywords, message, scope, limit=30):
    from .search_intent import query_variants
    found, seen = [], set()
    queries = query_variants(keywords, message)
    queries += list(filter(None, (build_match_query(keywords), build_or_match_query(keywords))))
    for query in dict.fromkeys(queries):
        inspected = []
        for row in ontology._page_candidates(db, query, *scope, limit=limit):
            key = row["source_id"], row["page_index"]
            bibliography = False if key in seen else ontology._is_bibliography(row["markdown"])
            if trace.active():
                inspected.append(dict(source_id=key[0], page_index=key[1], rank=row["rank"],
                                      excluded="duplicate" if key in seen else "bibliography" if bibliography else None))
            if key in seen or bibliography:
                continue
            seen.add(key)
            found.append(SearchHit(type="page", source_id=key[0], page_index=key[1],
                                   source_title=row["source_title"], snippet=safe_snippet(row["snip"]),
                                   score=row["rank"], precise=True, retrieval_method="fts"))
            if len(found) >= limit:
                trace.record("fts_probe", query=query, scope=scope, limit=limit, inspected=inspected, early_stop=True)
                return found
        trace.record("fts_probe", query=query, scope=scope, limit=limit, inspected=inspected, early_stop=False)
    return found


def _expanded(db, rows, keywords, message, baseline):
    """Bounded soft ontology scopes plus a global escape route; one embedding."""
    from .search_intent import intent_score
    try:
        ranges = ontology._chapter_ranges(db, {r.get("source_id") for r in rows}) if rows else {}
        scopes = list(dict.fromkeys(_scope(r, ranges) for r in rows))[:8]
        trace.record("scopes", scopes=scopes)
        species, sources = detect_query_species(message), source_species(db)
        fts, vector, branches = [], [], {}
        # Reserve capacity for both global branches even with eight local scopes.
        for scope in scopes:
            local = _intent_fts(db, keywords, message, scope, 12)
            trace.record("branch_fts", scope=scope, available=trace.hit_ids(local), selected=trace.hit_ids(local[:3]))
            fts.extend(local[:3])
            for h in local[:3]: branches.setdefault((h.source_id,h.page_index), set()).add("chapter_fts")
        # A non-empty but wrong ontology must not close off the rest of the corpus.
        global_fts = _intent_fts(db, keywords, message, (None,None,None), 16)
        trace.record("branch_fts", scope=(None,None,None), available=trace.hit_ids(global_fts), selected=trace.hit_ids(global_fts))
        fts.extend(global_fts)
        for h in global_fts: branches.setdefault((h.source_id,h.page_index), set()).add("global_fts")
        warnings = []
        try:
            if not embeddings.configured():
                raise VectorError("embedding_not_configured")
            snapshot = store.get()
            if trace.active():
                trace.record("vector_snapshot", corpus_id=snapshot.corpus_id, mapped_chunks=len(snapshot.rows), partial_coverage=snapshot.partial_coverage)
            mapped = {(r["source_id"],r["page_index"]) for r in snapshot.rows}
            allowed = _allowed_pages(db, mapped)
            if trace.active():
                excluded = sorted(mapped - allowed)
                trace.record("vector_eligibility", mapped_pages=len(mapped), allowed_pages=len(allowed),
                             excluded_pages=excluded[:256], excluded_pages_truncated=len(excluded)>256)
            candidates = snapshot.candidates(allowed_pages=allowed)
            if candidates:
                query = embeddings.embed_query(message, model=snapshot.model)
                scores = snapshot.compute_scores(query)
                for scope in scopes + [(None,None,None)]:
                    ids = tuple(j for j in candidates if _within(snapshot.rows[j]["source_id"],snapshot.rows[j]["page_index"],scope))
                    is_global = scope == (None,None,None)
                    raw = snapshot.search_scores(scores,50 if is_global else 3,ids)
                    hits = [SearchHit(type="page", precise=True, retrieval_method="vector",
                                     **{k:v for k,v in h.items() if k != "mapping_method"})
                            for h in raw
                            if h["cosine_score"] >= config.VECTOR_MIN_COSINE]
                    if is_global:
                        if species:
                            hits.sort(key=lambda h:tier_of(h,species,sources))
                        hits = hits[:16]
                    trace.record("branch_vector", scope=scope, threshold=config.VECTOR_MIN_COSINE,
                                 available=[{k:h.get(k) for k in ("source_id","page_index","chunk_id","cosine_score")} for h in raw],
                                 selected=trace.hit_ids(hits))
                    vector.extend(hits)
                    for h in hits: branches.setdefault((h.source_id,h.page_index),set()).add("global_vector" if is_global else "chapter_vector")
        except VectorError as exc:
            warnings.append(exc.code)
        fused = rrf(fts,vector)  # <= (8*3+16)*2 == 80 before ordering
        trace.record("fusion", hits=trace.hit_ids(fused))
        texts = {}
        keys = [(h.source_id,h.page_index) for h in fused]
        if keys:
            placeholders = ",".join("(?,?)" for _ in keys)
            for sid,page,markdown in db.execute("SELECT source_id,page_index,markdown FROM pages "
                                                f"WHERE (source_id,page_index) IN (VALUES {placeholders})",
                                                [v for key in keys for v in key]):
                texts[sid,page] = markdown or ""
        # Cheap intent preservation within candidate selection, not a learned reranker.
        positions = {(h.source_id,h.page_index):i for i,h in enumerate(fused)}
        fused.sort(key=lambda h: (tier_of(h,species,sources) if species else 0,
                                 -(1 / (10 + positions[h.source_id,h.page_index])
                                   + .04 * intent_score(message,texts.get((h.source_id,h.page_index),"")))))
        for h in fused:
            key = h.source_id,h.page_index
            local = any(_within(*key,s) for s in scopes)
            h.origin = "ontology" if local else "fulltext"
            info = ranges.get(h.source_id, {"chapters":[]})
            h.title = ontology._chapter_for_page(info["chapters"],h.page_index)
        log.info("candidate pool scopes=%d fts=%d vector=%d unique=%d routes=%s",len(scopes),len(fts),len(vector),len(fused),
                 {k:sum(k in v for v in branches.values()) for k in ("chapter_fts","global_fts","chapter_vector","global_vector")})
        chosen = fused if fused else baseline
        trace.record("candidate_order", hits=trace.hit_ids(chosen))
        if config.RERANK_ENABLED:
            from .relevance import select
            chosen, rerank_warnings = select(db, message, chosen)
            warnings.extend(rerank_warnings)
        trace.record("hybrid_top10", hits=trace.hit_ids(chosen[:10]), warnings=warnings)
        return chosen[:10], warnings
    except sqlite3.Error:
        return baseline,["vector_refinement_unavailable"]
