"""Opt-in chapter-scoped rank fusion. Errors preserve the caller's FTS hits."""
import sqlite3

from . import config, embeddings, ontology
from .db import build_match_query, build_or_match_query
from .schemas import SearchHit
from .snippets import safe_snippet
from .vectors import VectorError, store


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


def refine(db, rows, keywords, message, baseline):
    """One embedding for the union of eligible scopes; no keyword/model calls."""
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
