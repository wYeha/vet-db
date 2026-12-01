"""Build a separate vector artifact with rechecked exact page mappings."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

if __package__:
    from .audit_vector_pages import audit
    from .vector_mapping import fingerprint_connection, open_index
else:
    from audit_vector_pages import audit
    from vector_mapping import fingerprint_connection, open_index


def embedding_digest(db):
    digest = hashlib.sha256()
    for chunk_id, embedding in db.execute("SELECT chunk_id, embedding FROM chunks ORDER BY chunk_id"):
        digest.update(f"{chunk_id}:{len(embedding) if embedding is not None else -1}:".encode("ascii"))
        if embedding is not None:
            digest.update(embedding)
    return digest.hexdigest()


def stage(index_path, vector_path, output, sources, expected):
    # Exclusive creation protects the live artifact, existing backups, and aliases.
    with output.open("xb"):
        pass
    try:
        with closing(open_index(index_path)) as index, closing(sqlite3.connect(
            vector_path.resolve().as_uri() + "?mode=ro", uri=True
        )) as original, closing(sqlite3.connect(output)) as copy:
            original.backup(copy)
            meta = dict(copy.execute("SELECT key,value FROM meta"))
            if meta.get("index_fingerprint") != fingerprint_connection(index):
                raise ValueError("index fingerprint does not match the vector artifact")
            before = embedding_digest(copy)
            totals = {}
            with copy:
                for slug in dict.fromkeys(sources):
                    report = audit(index, copy, slug)
                    source_id, = index.execute("SELECT id FROM sources WHERE slug=?", (slug,)).fetchone()
                    counts = {"single": 0, "span": 0}
                    for row in report["candidates"]:
                        if not row.get("exact_unique"):
                            continue
                        page = row["page_index"]
                        end = row.get("end_page_index", page)
                        evidence = json.dumps({
                            "candidate_slug": slug,
                            "page_index": page,
                            "end_page_index": end,
                            "proof": "unique_exact_normalized_text",
                        })
                        cursor = copy.execute("""
                            UPDATE chunks SET source_id=?, source_slug=?, page_index=?,
                                mapping_status='mapped', mapping_method=?, mapping_evidence=?
                            WHERE chunk_id=? AND source_document_id=?
                                AND mapping_status!='mapped' AND embedding IS NOT NULL
                        """, (source_id, slug, page, "exact_page_span" if end != page else "exact_full_book",
                              evidence, row["chunk_id"], row["document_id"]))
                        if cursor.rowcount != 1:
                            raise ValueError(f"candidate no longer eligible: {row['chunk_id']}")
                        counts["span" if end != page else "single"] += 1
                    totals[slug] = counts
                added = sum(sum(counts.values()) for counts in totals.values())
                if added != expected:
                    raise ValueError(f"expected {expected} new mappings, found {added}")
                if embedding_digest(copy) != before:
                    raise ValueError("embedding digest changed")
                eligible, = copy.execute("""
                    SELECT COUNT(*) FROM chunks WHERE mapping_status='mapped' AND embedding IS NOT NULL
                """).fetchone()
                result = {"added": added, "eligible_chunks": eligible, "sources": totals,
                          "embedding_sha256": before}
                copy.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                             ("exact_page_mapping_revision", json.dumps(result)))
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("SQLite integrity check failed")
            return result
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="+")
    parser.add_argument("--index", type=Path, default=Path("data/index.db"))
    parser.add_argument("--vectors", type=Path, default=Path("data/vectors.db"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expected", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(stage(args.index, args.vectors, args.output, args.source, args.expected), indent=2))


if __name__ == "__main__":
    main()
