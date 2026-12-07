"""Offline metadata audit; --output creates a NEW staging copy, never edits --db.

Only insert proven article URLs and fill NULL curated toc.page_index. No network,
environment loading, title rewriting, fuzzy matching or new chapter generation.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

if __package__:
    from . import article_links as links
    from .remove_pharma import fingerprint
else:
    import article_links as links
    from remove_pharma import fingerprint

ROOT = Path(__file__).absolute().parents[1]
HEAD = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", re.M)
IMAGE = re.compile(r"!\[[^\]\n]*\]\([^\n)]*\)")
ARTICLE_CONTENTS = re.compile(r"^##\s+Содержание\s*$", re.M)
CONTENTS = re.compile(r"^(?:оглавление|содержание|contents|table of contents)\s*[:.]?$", re.I)
LEADER = re.compile(r"\.{2,}|…|\.{1}\s*\d+\s*$")
PAGE_REF = re.compile(r"(?:\.{2,}|…|\|\s*|\s{2,})\d+\s*\|?\s*$")


def sha(value):
    return hashlib.sha256(value).hexdigest()


def local_csv_inputs(root):
    # Non-strict resolve works on Windows directories whose ACL permits reading
    # children but denies the extra handle used by strict realpath. Each file
    # must still resolve inside root and actually open successfully.
    if not root.is_dir():
        raise ValueError("--csv-dir must be a directory")
    records, issues, paths = [], [], []
    for path in sorted(root.rglob("*.csv")):
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("CSV symlink escapes --csv-dir")
        paths.append(resolved)
        slugs = links.SLUGS.intersection(path.relative_to(root).parts) | (links.SLUGS & {path.stem})
        if len(slugs) != 1:
            issues.append({"csv": str(path.relative_to(root)), "status": "unknown_csv_source"})
            continue
        rows, notes = links.read_csv(path.read_bytes(), str(path.relative_to(root)), next(iter(slugs)))
        records.extend(rows)
        issues.extend(notes)
    return records, issues, paths


def title_key(value):
    return links.normalize_title(links.normalize_body(value))


def article_body(value):
    """Full body only: remove image locations and Markdown heading markers.

    HTML tags and whitespace are formatting; punctuation/case/word order stay.
    No substrings, stemming, token overlap or encoding conversions are used.
    """
    value = IMAGE.sub("", value or "")
    value = re.sub(r"^\s{0,3}#{1,6}\s+", "", value, flags=re.M)
    body = links.normalize_body(value)
    return body if len(body) >= 200 and len(re.findall(r"\w+", body)) >= 30 else None


def article_page_body(markdown):
    # Native article export has a title/author/date/source wrapper, then body.
    markers = list(ARTICLE_CONTENTS.finditer(markdown or ""))
    if len(markers) != 1:
        return None
    return article_body(markdown[markers[0].end():])


def plan_article_links(db, records):
    old = links._existing(db)
    pages, row_bodies, page_bodies = {}, defaultdict(set), defaultdict(set)
    for sid, slug, pi, md in db.execute(
        "SELECT s.id,s.slug,p.page_index,p.markdown FROM sources s JOIN pages p ON p.source_id=s.id"
    ):
        if slug not in links.SLUGS:
            continue
        key = (sid, pi)
        if key in pages:
            raise ValueError("Duplicate source/page identity")
        body = article_page_body(md)
        pages[key] = (slug, md, body)
        if body:
            page_bodies[slug, body].add(key)
    for idx, row in enumerate(records):
        for field in ("content", "content_html"):
            body = article_body(row[field])
            if body:
                row_bodies[row["slug"], body].add(idx)
    decisions, proposals = [], []
    for key, (slug, md, body) in sorted(pages.items()):
        if key in old:
            continue
        note = {"source_id": key[0], "page_index": key[1], "slug": slug,
                "status": "unresolved", "reason": "no_unique_full_body"}
        decisions.append(note)
        hits = row_bodies.get((slug, body), set())
        note["candidate_csv_rows"] = [records[i]["row"] for i in sorted(hits)]
        if not body or len(hits) != 1 or len(page_bodies[slug, body]) != 1:
            continue
        row = records[next(iter(hits))]
        heading = HEAD.match(md.strip())
        if not heading or title_key(heading[2]) not in {title_key(row[f]) for f in ("title", "full_title")}:
            note["reason"] = "body_title_disagreement"
            continue
        if not links.safe_url(row["link"]):
            note["reason"] = "unsafe_csv_url"
            continue
        # Embedded links corroborate but NEVER establish body identity alone.
        # A nonempty article_page_body already established one unique marker.
        marker = ARTICLE_CONTENTS.search(md)
        prefix = md[:marker.start()]
        embedded = re.findall(r"https?://[^\s<>]+", prefix)
        if embedded and set(embedded) != {row["link"]}:
            note["reason"] = "embedded_url_disagreement"
            continue
        evidence = {"method": "unique_exact_full_body_and_title", "csv": row["csv"],
                    "csv_row": row["row"], "csv_sha256": row.get("csv_sha256"),
                    "body_sha256": sha(body.encode()), "embedded_url_agrees": bool(embedded)}
        proposals.append(({"source_id": key[0], "page_index": key[1], "url": row["link"],
                           "title": row["full_title"] or row["title"],
                           "evidence": json.dumps(evidence, ensure_ascii=False)}, note))
    urls = defaultdict(set)
    for key, (url, _, _) in old.items():
        if not links.safe_url(url):
            raise ValueError("Unsafe existing URL")
        urls[links.url_identity(url)].add(key)
    for proposal, _ in proposals:
        urls[links.url_identity(proposal["url"])].add((proposal["source_id"], proposal["page_index"]))
    accepted = []
    for proposal, note in proposals:
        if len(urls[links.url_identity(proposal["url"])]) != 1:
            note["reason"] = "url_conflict"
            continue
        note.update(status="accepted", reason="unique_exact_full_body_and_title",
                    evidence=json.loads(proposal["evidence"]))
        accepted.append(proposal)
    return {"decisions": decisions, "links": accepted, "existing_links": len(old)}


def printed_toc(markdown):
    """Conservative whole-page exclusion, including contents continuations."""
    lines = [line.strip().lstrip("# ") for line in (markdown or "").splitlines() if line.strip()]
    if any(CONTENTS.fullmatch(links.normalize_body(line)) for line in lines):
        return True
    # OCR TOCs commonly have dotted leaders or page-number table columns.
    if sum(bool(LEADER.search(line)) for line in lines) >= 2:
        return True
    return sum(bool(PAGE_REF.search(line)) for line in lines) >= 3


def body_headers(pages):
    headers, excluded = [], []
    for pi, md in pages:
        if printed_toc(md):
            excluded.append(pi)
            continue
        # Fenced code cannot provide chapter evidence.
        md = re.sub(r"^\s*```[^\n]*\n.*?^\s*```\s*$", "", md or "", flags=re.M | re.S)
        for m in HEAD.finditer(md):
            if LEADER.search(m[2]) or CONTENTS.fullmatch(links.normalize_body(m[2])):
                continue
            headers.append({"title": m[2], "level": len(m[1]), "page_index": pi})
    return headers, excluded


def evidence_files(root, slug):
    """Existing coordinates are hints; they must agree with exact body headers."""
    maps, annotations, inputs = defaultdict(set), defaultdict(set), []
    path = root / "chapters" / (slug + ".json")
    if path.is_file():
        if not path.resolve().is_relative_to(root):
            raise ValueError("Chapter artifact escapes --ontology")
        data = path.read_bytes()
        obj = json.loads(data)
        if obj.get("slug") != slug:
            raise ValueError("Chapter artifact slug mismatch")
        for row in obj.get("chapters", []):
            if isinstance(row.get("start"), int) and not isinstance(row["start"], bool):
                maps[title_key(row["title"])].add(row["start"])
        inputs.append({"path": str(path), "sha256": sha(data)})
    path = root / "annotations" / (slug + ".md")
    if path.is_file():
        if not path.resolve().is_relative_to(root):
            raise ValueError("Annotation artifact escapes --ontology")
        data = path.read_bytes()
        text = data.decode("utf-8")
        if re.search(r"<!--\s*pages:\s*1-based", text.split("\n", 1)[0]):
            for m in re.finditer(r"^###\s+(.+?)\s*\([^\n]*?стр\.?\s*(\d+)[^\n]*\)\s*$", text, re.M):
                annotations[title_key(m[1])].add(int(m[2]) - 1)
        inputs.append({"path": str(path), "sha256": sha(data)})
    return maps, annotations, inputs


def plan_toc(db, ontology):
    decisions, updates, inventories, inputs, missing = [], [], {}, [], []
    for sid, slug in db.execute("SELECT id,slug FROM sources ORDER BY id"):
        pages = db.execute("SELECT page_index,markdown FROM pages WHERE source_id=? ORDER BY page_index", (sid,)).fetchall()
        if len({pi for pi, _ in pages}) != len(pages):
            raise ValueError("Duplicate source/page identity")
        headers, excluded = body_headers(pages)
        inventories[sid] = headers
        by_title = defaultdict(set)
        for h in headers:
            by_title[title_key(h["title"])].add(h["page_index"])
        maps, annotations, source_inputs = evidence_files(ontology, slug)
        inputs.extend(source_inputs)
        curated = db.execute("SELECT id,title,level,page_index FROM toc WHERE source_id=? AND origin='curated' ORDER BY id", (sid,)).fetchall()
        if not curated and slug not in links.SLUGS:
            md_toc = [{"toc_id": tid, "title": title, "level": level, "page_index": pi,
                       "reader_link": f"/#/source/{sid}?page={pi}"} for tid, title, level, pi in db.execute(
                           "SELECT id,title,level,page_index FROM toc WHERE source_id=? AND origin='markdown' ORDER BY id", (sid,))]
            missing.append({"source_id": sid, "slug": slug, "pages": len(pages),
                            "markdown_toc": md_toc, "actual_body_headers": [
                                {**h, "reader_link": f"/#/source/{sid}?page={h['page_index']}"} for h in headers],
                            "excluded_printed_toc_pages": excluded,
                            "decision": "retain_existing_markdown_toc_no_invented_curated_chapters"})
        proposed, book_notes = {}, []
        for tid, title, level, pi in curated:
            if pi is not None:
                proposed[tid] = pi
                continue
            key = title_key(title)
            hits = by_title.get(key, set())
            note = {"toc_id": tid, "source_id": sid, "slug": slug, "title": title,
                    "status": "unresolved", "reason": "no_unique_exact_body_header",
                    "body_header_pages": sorted(hits), "chapter_map_pages": sorted(maps.get(key, set())),
                    "annotation_pages": sorted(annotations.get(key, set())),
                    "excluded_printed_toc_pages": excluded}
            decisions.append(note)
            book_notes.append(note)
            if len(hits) != 1:
                continue
            target = next(iter(hits))
            hints = maps.get(key, set()) | annotations.get(key, set())
            if hints and hints != {target}:
                note["reason"] = "artifact_body_header_disagreement"
                continue
            note.update(candidate_page_index=target, reason="unique_exact_body_header")
            proposed[tid] = target
        # Check the ENTIRE resulting ordered chapter sequence, including all
        # existing anchors and proposals. Never greedily choose a later match.
        anchors = [(tid, proposed[tid]) for tid, *_ in curated if tid in proposed]
        bad = {tid for left, right in zip(anchors, anchors[1:]) if left[1] > right[1] for tid in (left[0], right[0])}
        for note in book_notes:
            if "candidate_page_index" not in note:
                continue
            if bad:
                note["reason"] = "nonmonotonic_book_sequence"
                continue
            note["status"] = "accepted"
            updates.append({"toc_id": note["toc_id"], "source_id": sid,
                            "page_index": note["candidate_page_index"], "title": note["title"]})
    return {"decisions": decisions, "updates": updates, "missing_curated": missing,
            "evidence_inputs": inputs}, inventories


def title_inventory(db, records, headers):
    """Inventory only. Reversible encoding is not authority to replace text."""
    items = []
    values = [("sources", sid, sid, None, title) for sid, title in db.execute("SELECT id,title FROM sources")]
    values += [("toc", tid, sid, pi, title) for tid, sid, pi, title in db.execute("SELECT id,source_id,page_index,title FROM toc")]
    values += [("page_source_urls", f"{sid}:{pi}", sid, pi, title) for (sid, pi), (_, title, _) in links._existing(db).items()]
    for idx, r in enumerate(records):
        for field in ("title", "full_title"):
            values.append(("csv." + field, f"{r['csv']}:{r['row']}", None, None, r[field]))
    for table, identity, sid, pi, value in values:
        issue = links.title_encoding_issues(value or "")
        if not issue:
            continue
        authoritative = set()
        for encoding in ("cp1251", "cp1252", "latin1"):
            try:
                candidate = value.encode(encoding).decode("utf-8")
                if candidate == value or candidate.encode("utf-8").decode(encoding) != value:
                    continue
                matches = [h for h in headers.get(sid, []) if h["page_index"] == pi and
                           title_key(h["title"]) == title_key(candidate)]
                if matches:
                    authoritative.add(candidate)
            except UnicodeError:
                pass
        items.append({"table": table, "identity": identity, "source_id": sid,
                      "page_index": pi, "title": value, "issue": issue,
                      "authoritative_candidates": sorted(authoritative), "modified": False})
    return {"values_inspected": len(values), "suspects": items, "corrections_staged": 0,
            "policy": "inventory_only_titles_and_existing_urls_immutable"}


def stable_fingerprint(db, full=None):
    full = full if full is not None else fingerprint(db, include_catalog=True)
    result = {"schema": list(full["schema"]), "tables": dict(full["tables"])}
    for name in ("toc", "page_source_urls"):
        result["tables"].pop(name, None)
    # Only a missing URL table may be added; all other schema stays byte-identical.
    result["schema"] = [row for row in result["schema"] if row[2] != "page_source_urls"]
    return result


def snapshot_toc(db):
    return db.execute("SELECT * FROM toc ORDER BY id").fetchall()


def stage(db, report, output):
    full_before = fingerprint(db, include_catalog=True)
    before = stable_fingerprint(db, full_before)
    original_toc = snapshot_toc(db)
    columns = [r[1] for r in db.execute("PRAGMA table_info(toc)")]
    pi_col, id_col = columns.index("page_index"), columns.index("id")
    expected = {r["toc_id"]: r["page_index"] for r in report["toc"]["updates"]}
    wanted_toc = [tuple(expected.get(row[id_col], v) if i == pi_col else v
                        for i, v in enumerate(row)) for row in original_toc]
    original_links = links._existing(db)
    with output.open("xb"):
        pass
    with closing(sqlite3.connect(output)) as dest:
        db.backup(dest)
        if stable_fingerprint(dest) != before or snapshot_toc(dest) != original_toc or links._existing(dest) != original_links:
            raise RuntimeError("Staging snapshot differs from source")
        dest.execute("BEGIN IMMEDIATE")
        try:
            if dest.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name IN ('toc','page_source_urls')").fetchone():
                raise ValueError("Metadata triggers are unsupported")
            links.insert_links(dest, {"links": report["articles"]["links"]})
            for update in report["toc"]["updates"]:
                cursor = dest.execute("UPDATE toc SET page_index=? WHERE id=? AND source_id=? AND origin='curated' AND page_index IS NULL",
                                      (update["page_index"], update["toc_id"], update["source_id"]))
                if cursor.rowcount != 1:
                    raise RuntimeError("Stale or non-NULL curated page")
            full_after = fingerprint(dest, include_catalog=True)
            after = stable_fingerprint(dest, full_after)
            if after != before or snapshot_toc(dest) != wanted_toc:
                raise RuntimeError("Non-allowed data changed; staging rolled back")
            expected_links = dict(original_links)
            for r in report["articles"]["links"]:
                expected_links[r["source_id"], r["page_index"]] = (r["url"], r["title"], r["evidence"])
            if links._existing(dest) != expected_links:
                raise RuntimeError("Existing URL metadata changed")
            if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Staging integrity check failed")
            dest.commit()
        except Exception:
            dest.rollback()
            raise
    return {"before": before, "after": after, "unchanged": True,
            "metadata_before": {name: full_before["tables"].get(name) for name in ("sources", "toc", "page_source_urls")},
            "metadata_after": {name: full_after["tables"].get(name) for name in ("sources", "toc", "page_source_urls")},
            "toc_only_expected_null_pages_filled": True, "old_links_unchanged": True}


def audit(db_path, report_path, output=None, *, csv_dir=ROOT / "data/article-links-cache",
          ontology=ROOT / "ontology", prior_report=ROOT / "data/vector-dumps/article-links-apply-dec03.json"):
    db_path, report_path = Path(db_path).resolve(), Path(report_path).resolve()
    output = Path(output).resolve() if output else None
    csv_dir, ontology, prior_report = Path(csv_dir).resolve(), Path(ontology).resolve(), Path(prior_report).resolve()
    if not db_path.is_file():
        raise ValueError("--db must exist")
    # Resolve links, reject aliases/sidecars and exclusively create all outputs.
    protected = {Path(str(db_path) + s) for s in ("", "-wal", "-shm", "-journal")}
    outputs = [report_path] + ([output] if output else [])
    if len(set(outputs)) != len(outputs) or any(p.exists() or p in protected or p == prior_report or
            p.is_relative_to(csv_dir) or p.is_relative_to(ontology) for p in outputs):
        raise ValueError("Outputs must be separate NEW files outside all evidence inputs and DB sidecars")
    if output and report_path in {Path(str(output) + s) for s in ("-wal", "-shm", "-journal")}:
        raise ValueError("Report cannot be a staging database sidecar")
    records, issues, inputs = local_csv_inputs(csv_dir)
    prior = json.loads(prior_report.read_text(encoding="utf-8")) if prior_report.is_file() else None
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        pages_before = links.pages_fingerprint(db)
        toc_plan, headers = plan_toc(db, ontology)
        report = {"version": 1, "mode": "staging" if output else "audit", "original_open_mode": "ro",
                  "original_modified": False, "state": "planned", "articles": plan_article_links(db, records),
                  "toc": toc_plan, "titles": title_inventory(db, records, headers), "csv_issues": issues,
                  "csv_inputs": [{"path": str(p), "sha256": sha(p.read_bytes())} for p in inputs],
                  "prior_article_report": {"path": str(prior_report), "sha256": sha(prior_report.read_bytes()),
                                           "unlinked_pages": prior.get("pages", [])} if prior else None,
                  "pages_before": pages_before}
        report["counts"] = {"article_links_accepted": len(report["articles"]["links"]),
                            "article_links_unresolved": sum(n["status"] != "accepted" for n in report["articles"]["decisions"]),
                            "curated_pages_accepted": len(toc_plan["updates"]),
                            "curated_pages_unresolved": sum(n["status"] != "accepted" for n in toc_plan["decisions"]),
                            "books_without_curated": len(toc_plan["missing_curated"]),
                            "title_suspects": len(report["titles"]["suspects"]), "title_corrections": 0}
        # Reserve report before any staging mutation. Failures are explicit.
        with report_path.open("x", encoding="utf-8") as handle:
            try:
                report["preservation"] = stage(db, report, output) if output else {"audit_only": True}
                report["pages_after"] = links.pages_fingerprint(db)
                if report["pages_after"] != pages_before:
                    raise RuntimeError("Source pages snapshot changed")
                report["state"] = "staged" if output else "audited"
            except Exception as exc:
                report.update(state="failed", error=type(exc).__name__)
                raise
            finally:
                json.dump(report, handle, ensure_ascii=False, indent=2)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="NEW staging SQLite copy; source always read-only")
    parser.add_argument("--csv-dir", type=Path, default=ROOT / "data/article-links-cache")
    parser.add_argument("--ontology", type=Path, default=ROOT / "ontology")
    parser.add_argument("--prior-report", type=Path, default=ROOT / "data/vector-dumps/article-links-apply-dec03.json")
    args = parser.parse_args(argv)
    try:
        report = audit(args.db, args.report, args.output, csv_dir=args.csv_dir, ontology=args.ontology, prior_report=args.prior_report)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"Source metadata audit aborted: {exc}\n")
    print(json.dumps({"state": report["state"], "counts": report["counts"]}))


if __name__ == "__main__":
    main()
