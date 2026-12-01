"""Find evidence for missing vector page mappings without changing either index."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3

if __package__:
    from .vector_mapping import ARTICLE_SLUGS, THRESHOLDS, normalize, open_index, shingles
else:
    from vector_mapping import ARTICLE_SLUGS, THRESHOLDS, normalize, open_index, shingles

# Candidate confirmed by the dump title and 46 unique whole-corpus text matches.
DOCUMENT_CANDIDATES = {
    "guide_to_working_on_growing_and_fattening": (
        12, "Руководство по работе на доращивании и откорме"
    ),
}

def rank_pages(grams, postings):
    scores = Counter(page for gram in grams for page in postings.get(gram, ()))
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def exact_locations(chunk_text, pages, *, allow_spans=True):
    """List exact page hits and hits that actually cross an adjacent boundary."""
    matches = {(page, page) for page, text in pages.items() if chunk_text in f" {text} "}
    if not allow_spans:
        return matches
    for page, left in pages.items():
        right = pages.get(page + 1)
        if not left or not right:
            continue
        joined = f" {left} {right} "
        boundary = len(left) + 1
        start = joined.find(chunk_text)
        while start >= 0:
            if start < boundary and start + len(chunk_text) > boundary + 1:
                matches.add((page, page + 1))
                break
            start = joined.find(chunk_text, start + 1)
    return matches


def audit(index, vectors, slug):
    source = index.execute("SELECT id FROM sources WHERE slug=?", (slug,)).fetchone()
    if source is None:
        raise ValueError(f"unknown source: {slug}")
    pages = {
        page: normalize(text)
        for page, text in index.execute(
            "SELECT page_index, markdown FROM pages WHERE source_id=?", (source[0],)
        )
    }
    page_grams = {page: shingles(text) for page, text in pages.items()}
    allow_spans = slug not in ARTICLE_SLUGS
    postings = defaultdict(list)
    for page, grams in page_grams.items():
        for gram in grams:
            postings[gram].append(page)

    # Document membership comes from the existing import's candidate evidence.
    candidate = DOCUMENT_CANDIDATES.get(slug)
    document_id = None
    if candidate:
        found = vectors.execute(
            "SELECT name FROM documents WHERE source_document_id=?", (candidate[0],)
        ).fetchone()
        if found and normalize(found[0]) == normalize(candidate[1]):
            document_id = candidate[0]
    rows = vectors.execute("""
        SELECT chunk_id, source_document_id, raw_page_number, content, mapping_status
        FROM chunks
        WHERE source_slug = ? OR json_extract(mapping_evidence, '$.candidate_slug') = ?
           OR (source_document_id = ? AND source_slug IS NULL
               AND json_extract(mapping_evidence, '$.candidate_slug') IS NULL)
        ORDER BY chunk_id
    """, (slug, slug, document_id))
    counts, offsets, candidates, examples = Counter(), Counter(), [], []
    for chunk_id, doc, raw_page, content, status in rows:
        counts["total"] += 1
        if status == "mapped":
            counts["already_mapped"] += 1
            continue
        words = normalize(content).split()
        chunk_text = f" {' '.join(words)} "
        grams = shingles(content)
        if len(grams) < THRESHOLDS["min_shingles"]:
            counts["short"] += 1
            continue
        ranked = rank_pages(grams, postings)
        if not ranked:
            counts["no_overlap"] += 1
            continue
        best_page, matches = ranked[0]
        overlap = matches / len(grams)
        margin = (matches - (ranked[1][1] if len(ranked) > 1 else 0)) / len(grams)
        anchor = any(
            f" {' '.join(words[i:i + 24])} " in f" {pages[best_page]} "
            for i in range(0, len(words) - 23, 6)
        )
        row = dict(chunk_id=chunk_id, document_id=doc, raw_page_number=raw_page,
                   page_index=best_page, overlap=round(overlap, 4), margin=round(margin, 4))
        if overlap >= THRESHOLDS["overlap"] and margin >= THRESHOLDS["margin"] and anchor:
            counts["single_page_candidate"] += 1
            row["exact_containment"] = chunk_text in f" {pages[best_page]} "
            if row["exact_containment"]:
                counts["single_page_exact"] += 1
                row["exact_unique"] = exact_locations(
                    chunk_text, pages, allow_spans=allow_spans
                ) == {(best_page, best_page)}
                if row["exact_unique"]:
                    counts["single_page_exact_unique"] += 1
            if raw_page is not None:
                row["delta"] = best_page - (raw_page - 1)
                offsets[row["delta"]] += 1
            candidates.append(row)
            continue

        # A split candidate needs an exact anchor spanning the physical page break.
        # Consider all adjacent pairs with lexical evidence to detect ambiguity.
        starts = {start for page, _ in ranked for start in (page - 1, page)} if allow_spans else ()
        spans = []
        for page in sorted(starts):
            if page not in pages or page + 1 not in pages:
                continue
            left, right = pages[page].split(), pages[page + 1].split()
            if len(left) < 12 or len(right) < 12:
                continue
            boundary = " ".join(left[-12:] + right[:12])
            if f" {boundary} " not in chunk_text:
                continue
            combined = page_grams[page] | page_grams[page + 1] | shingles(boundary)
            span_overlap = len(grams & combined) / len(grams)
            if span_overlap >= THRESHOLDS["overlap"]:
                exact = chunk_text in f" {pages[page]} {pages[page + 1]} "
                spans.append((page, span_overlap, exact))
        if len(spans) == 1:
            page, span_overlap, exact = spans[0]
            counts["two_page_candidate"] += 1
            if exact:
                counts["two_page_exact"] += 1
            unique = exact and exact_locations(chunk_text, pages) == {(page, page + 1)}
            if unique:
                counts["two_page_exact_unique"] += 1
            candidates.append(dict(row, best_single_page_index=best_page, page_index=page,
                                   end_page_index=page + 1, span_overlap=round(span_overlap, 4),
                                   exact_containment=exact, exact_unique=unique))
        else:
            counts["unresolved"] += 1
            if len(examples) < 20:
                examples.append(row)
    return dict(source_slug=slug, page_count=len(pages), counts=dict(counts),
                single_page_offsets=dict(offsets.most_common()), candidates=candidates,
                unresolved_examples=examples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="+")
    parser.add_argument("--index", type=Path, default=Path("data/index.db"))
    parser.add_argument("--vectors", type=Path, default=Path("data/vectors.db"))
    args = parser.parse_args()
    with closing(open_index(args.index)) as index, closing(sqlite3.connect(
        args.vectors.resolve().as_uri() + "?mode=ro", uri=True
    )) as vectors:
        vectors.execute("BEGIN")
        reports = [audit(index, vectors, slug) for slug in args.source]
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
