"""Offline, conservative article URL metadata importer. Dry-run unless --apply.

CSV inputs are read only. No SQL from inputs is executed; no network is used.
See docs/SOURCE_CLEANUP.md for layout, matching rules and operator commands.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
import hashlib
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit, parse_qsl

SLUGS = frozenset(("vic_articles_avian", "vic_articles_swine"))
SCHEMA = """CREATE TABLE IF NOT EXISTS page_source_urls(
    source_id INTEGER NOT NULL, page_index INTEGER NOT NULL,
    url TEXT NOT NULL, title TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY(source_id,page_index),
    CHECK(page_index >= 0), CHECK(url LIKE 'https://%' OR url LIKE 'http://%'))"""
HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", re.M)


def normalize_title(value):
    value = unicodedata.normalize("NFKC", html.unescape(value or "")).casefold()
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def title_encoding_issues(value):
    """Report reversible mojibake candidates; a roundtrip alone proves no intent.

    Never automatically replace a title: even a reversible transformation may
    damage legitimate text. No lossy encode/decode or replacement characters.
    """
    candidates = set()
    for encoding in ("cp1251", "cp1252", "latin1"):
        try:
            candidate = value.encode(encoding).decode("utf-8")
            if candidate != value and candidate.encode("utf-8").decode(encoding) == value:
                candidates.add(candidate)
        except UnicodeError:
            pass
    if "\ufffd" in value:
        return "replacement_character"
    return "reversible_encoding_candidate_unmodified" if candidates else None


def safe_url(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        return False
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            return False
        _ = url.port
        # These are article links, never temporary credentials / presigned URLs.
        return not any(k.casefold().startswith(("x-amz-", "x-goog-")) or
                       k.casefold() in ("signature", "sig", "awsaccesskeyid", "googleaccessid",
                                        "key-pair-id", "policy", "token", "access_token")
                       for k, _ in parse_qsl(url.query))
    except ValueError:
        return False


def url_identity(value):
    url = urlsplit(value)
    host = url.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = url.port
    if port and (url.scheme, port) not in (("http", 80), ("https", 443)):
        host += f":{port}"
    return url._replace(netloc=host, fragment="", path=url.path or "/").geturl()


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def normalize_body(value):
    parser = _Text()
    parser.feed(value or "")
    # Formatting only: retain punctuation, case, words and order. No substrings.
    return " ".join(unicodedata.normalize("NFC", html.unescape(" ".join(parser.parts))).split())


def strong_body(value):
    text = normalize_body(value)
    return text if len(text) >= 200 and len(re.findall(r"\w+", text)) >= 30 else None


def page_keys(markdown):
    stripped = (markdown or "").strip()
    heading = HEADING.match(stripped)
    first = stripped.splitlines()[0] if stripped else ""
    title = heading.group(1) if heading else (first if len(first) <= 300 else "")
    bodies = {body for body in (strong_body(stripped), strong_body(
        stripped[heading.end():] if heading else stripped)) if body}
    return normalize_title(title), bodies


def _read_csv(data, name, slug):
    """Return records plus diagnostics. Strict named columns, never row order."""
    text = data.decode("utf-8-sig", "strict")
    # Native exports use ordinary comma CSV with doubled quotes. Sniffer on a
    # truncated content_html sample can infer doublequote=False and turn quoted
    # newlines into thousands of fake records, even with the correct delimiter.
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=",",
                            quotechar='"', doublequote=True, strict=True)
    fields = [f.strip().casefold() for f in (reader.fieldnames or [])]
    if len(fields) != len(set(fields)) or not {"title", "full_title", "link"} <= set(fields):
        raise ValueError(f"Unsupported or duplicate CSV columns: {name}")
    reader.fieldnames = fields
    records, issues = [], []
    for ordinal, row in enumerate(reader, 2):
        base = {"csv": name, "row": ordinal, "slug": slug}
        if None in row or any(v is None for v in row.values()):
            issues.append({**base, "status": "unparsed_row"})
            continue
        record = {**base, **{k: row.get(k, "") for k in
                            ("title", "full_title", "link", "content", "content_html")}}
        records.append(record)
    return records, issues


def read_csv(data, name, slug):
    # Real content_html fields exceed Python's default 128 KiB CSV field limit.
    previous = csv.field_size_limit(16 * 1024 * 1024)
    try:
        records, issues = _read_csv(data, name, slug)
        for record in records:
            record["csv_sha256"] = hashlib.sha256(data).hexdigest()
        return records, issues
    except (UnicodeError, ValueError, csv.Error) as exc:
        return [], [{"csv": name, "slug": slug, "status": "unparsed_csv",
                     "reason": type(exc).__name__, "unparsed_rows": None}]
    finally:
        csv.field_size_limit(previous)


def local_inputs(csv_dir):
    root = Path(csv_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("--csv-dir must be a directory")
    records, issues, paths = [], [], []
    for path in sorted(root.rglob("*.csv")):
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError("CSV symlink escapes --csv-dir")
        paths.append(resolved)
        slugs = SLUGS.intersection(path.relative_to(root).parts) | (SLUGS & {path.stem})
        if len(slugs) != 1:
            issues.append({"csv": str(path.relative_to(root)), "status": "unknown_csv_source"})
            continue
        rows, notes = read_csv(path.read_bytes(), str(path.relative_to(root)), next(iter(slugs)))
        records.extend(rows)
        issues.extend(notes)
    return records, issues, paths


def _existing(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='page_source_urls' AND type='table'").fetchone():
        return {}
    return {(sid, pi): (url, title, evidence) for sid, pi, url, title, evidence in db.execute(
        "SELECT source_id,page_index,url,title,evidence FROM page_source_urls")}


def plan_links(db, records, issues=()):
    report = {"version": 1, "rows": list(issues), "pages": [], "links": []}
    pages = defaultdict(dict)
    for sid, slug, pi, md in db.execute(
        "SELECT s.id,s.slug,p.page_index,p.markdown FROM sources s JOIN pages p ON p.source_id=s.id"
    ):
        if slug not in SLUGS:
            continue
        key = (sid, pi)
        if key in pages[slug]:
            raise ValueError("Duplicate source/page identity")
        pages[slug][key] = page_keys(md)
    proposals = []
    for slug in sorted(SLUGS):
        rows = [r for r in records if r["slug"] == slug]
        title_pages, body_pages, title_rows, body_rows = (defaultdict(set) for _ in range(4))
        for key, (title, bodies) in pages[slug].items():
            if title:
                title_pages[title].add(key)
            for body in bodies:
                body_pages[body].add(key)
        for idx, row in enumerate(rows):
            for name in ("title", "full_title"):
                title = normalize_title(row[name])
                if title:
                    title_rows[title].add(idx)
            for name in ("content", "content_html"):
                body = strong_body(row[name])
                if body:
                    body_rows[body].add(idx)
        for idx, row in enumerate(rows):
            note = {k: row[k] for k in ("slug", "csv", "row")}
            note["title"] = row["full_title"] or row["title"]
            encoding = title_encoding_issues(note["title"])
            if encoding:
                note["encoding_warning"] = encoding
            report["rows"].append(note)
            if not safe_url(row["link"]):
                note["status"] = "invalid_url"
                continue
            candidates, unique, methods = set(), set(), set()
            for fields, page_index, row_index, norm, method in (
                (("title", "full_title"), title_pages, title_rows, normalize_title, "unique_title"),
                (("content", "content_html"), body_pages, body_rows, strong_body, "exact_strong_body"),
            ):
                for field in fields:
                    value = norm(row[field])
                    hits = page_index.get(value, set())
                    candidates.update(hits)
                    if len(hits) == 1 and len(row_index[value]) == 1:
                        unique.update(hits)
                        methods.add(method)
            if len(unique) != 1 or candidates != unique:
                note["status"] = "ambiguous" if candidates else "unmatched"
                note["candidate_pages"] = [list(k) for k in sorted(candidates)]
                continue
            sid, pi = next(iter(unique))
            note.update(status="matched", source_id=sid, page_index=pi)
            evidence = {"methods": sorted(methods), "csv": row["csv"], "row": row["row"],
                        "csv_sha256": row.get("csv_sha256"),
                        "csv_titles": [row["title"], row["full_title"]],
                        "body_sha256": [hashlib.sha256(b.encode()).hexdigest()
                                        for b in sorted({strong_body(row[f]) for f in
                                                         ("content", "content_html")} - {None})]}
            proposals.append(({"source_id": sid, "page_index": pi, "url": row["link"],
                               "title": note["title"], "evidence": json.dumps(evidence, ensure_ascii=False)}, note))
    old = _existing(db)
    by_page, by_url = defaultdict(set), defaultdict(set)
    proposed_rows = Counter((link["source_id"], link["page_index"]) for link, _ in proposals)
    for key, (url, _, _) in old.items():
        by_page[key].add(url)
        if not safe_url(url):
            raise ValueError("Unsafe existing metadata URL")
        by_url[url_identity(url)].add(key)
    for link, _ in proposals:
        key = (link["source_id"], link["page_index"])
        by_page[key].add(link["url"])
        by_url[url_identity(link["url"])].add(key)
    for link, note in proposals:
        key = (link["source_id"], link["page_index"])
        if len(by_page[key]) != 1 or len(by_url[url_identity(link["url"])]) != 1:
            note["status"] = "url_conflict"
        elif proposed_rows[key] != 1:
            note["status"] = "row_conflict"
        elif key in old:
            note["status"] = "existing"
        elif link not in report["links"]:
            report["links"].append(link)
    covered = set(old) | {(x["source_id"], x["page_index"]) for x in report["links"]}
    for slug, items in sorted(pages.items()):
        if items and not any(r["slug"] == slug for r in records):
            report["rows"].append({"slug": slug, "status": "missing_csv"})
        for sid, pi in sorted(items):
            if (sid, pi) not in covered:
                report["pages"].append({"source_id": sid, "page_index": pi, "status": "unlinked"})
    report["counts"] = dict(Counter(r["status"] for r in report["rows"]))
    report["counts"].update(links_to_add=len(report["links"]), unlinked_pages=len(report["pages"]))
    return report


def pages_fingerprint(db):
    digest = hashlib.sha256()
    count = 0
    for row in db.execute("SELECT * FROM pages ORDER BY id"):
        digest.update(json.dumps(tuple(row), ensure_ascii=True).encode())
        digest.update(b"\n")
        count += 1
    return {"rows": count, "sha256": digest.hexdigest()}


def preserved_fingerprint(db):
    # Reuse the catalog migration's logical hashing (FTS shadows, rowids, blobs,
    # optional vector tables and schema included); ignore only URL metadata.
    if __package__:
        from .remove_pharma import fingerprint
    else:
        from remove_pharma import fingerprint
    result = fingerprint(db, include_catalog=True)
    result["tables"].pop("page_source_urls", None)
    result["schema"] = [row for row in result["schema"] if row[2] != "page_source_urls"]
    return result


def insert_links(db, report):
    """Caller owns transaction; used by both offline apply and fresh ingest."""
    db.execute(SCHEMA)
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name='page_source_urls'").fetchone():
        raise ValueError("Metadata table triggers are not supported")
    db.executemany("INSERT INTO page_source_urls(source_id,page_index,url,title,evidence) VALUES(?,?,?,?,?)",
                   [(r["source_id"], r["page_index"], r["url"], r["title"], r["evidence"])
                    for r in report["links"]])
    urls = set()
    for sid, pi, url, title, evidence in db.execute(
        "SELECT source_id,page_index,url,title,evidence FROM page_source_urls"
    ):
        if not safe_url(url) or url_identity(url) in urls:
            raise ValueError("Unsafe or ambiguous URL in metadata table")
        urls.add(url_identity(url))
        if db.execute("SELECT count(*) FROM pages WHERE source_id=? AND page_index=?", (sid, pi)).fetchone()[0] != 1:
            raise ValueError("Metadata does not identify exactly one page")


def import_links(db_path, csv_dir, report_path, *, apply=False, backup_path=None):
    db_path = Path(db_path).resolve(strict=True)
    report_path = Path(report_path).resolve()
    backup_path = Path(backup_path).resolve() if backup_path else None
    records, issues, inputs = local_inputs(csv_dir)
    if apply and backup_path is None:
        raise ValueError("--backup is required with --apply")
    outputs = [report_path] + ([backup_path] if backup_path else [])
    sidecars = {Path(str(db_path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
    if len(set(outputs)) != len(outputs) or any(p in sidecars or p in inputs or p.exists() or
            p.is_relative_to(Path(csv_dir).resolve()) for p in outputs):
        raise ValueError("Report/backup must be separate, new files, never DB or CSV inputs")
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(db_path.as_uri() + f"?mode={mode}", uri=True)) as db:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        try:
            before = pages_fingerprint(db)
            preserved = preserved_fingerprint(db) if apply else None
            report = plan_links(db, records, issues)
            report.update(mode="apply" if apply else "dry-run", applied=False, state="planned", pages_before=before)
            # Reserve report before mutation; failing to open it must never commit changes.
            with report_path.open("x", encoding="utf-8") as output:
                def write_report():
                    output.seek(0)
                    output.truncate()
                    json.dump(report, output, ensure_ascii=False, indent=2)
                    output.flush()
                try:
                    if apply:
                        with backup_path.open("xb"):
                            pass
                        # Writer reservation prevents races; separate reader backs up committed
                        # state including WAL, before any schema/data mutation in this transaction.
                        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as source:
                            with closing(sqlite3.connect(backup_path)) as backup:
                                source.backup(backup)
                                if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                                    raise RuntimeError("Backup integrity check failed")
                                if pages_fingerprint(backup) != before or preserved_fingerprint(backup) != preserved:
                                    raise RuntimeError("Backup snapshot differs")
                        insert_links(db, report)
                        if pages_fingerprint(db) != before:
                            raise RuntimeError("Pages changed; transaction rolled back")
                        if preserved_fingerprint(db) != preserved:
                            raise RuntimeError("Non-metadata tables changed; transaction rolled back")
                    report["pages_after"] = pages_fingerprint(db)
                    report["state"] = "prepared"
                    write_report()
                    db.commit()
                    report["applied"] = apply
                    report["state"] = "committed" if apply else "dry-run"
                    write_report()
                except Exception as exc:
                    db.rollback()
                    if report["state"] != "committed":
                        report.update(applied=False, state="rolled_back", error=type(exc).__name__)
                        write_report()
                    raise
            return report
        except Exception:
            db.rollback()
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--csv-dir", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--backup", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = import_links(args.db, args.csv_dir, args.report, apply=args.apply, backup_path=args.backup)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, csv.Error) as exc:
        parser.exit(1, f"Article links aborted: {exc}\n")
    # No input text, article URLs or SQL payloads in terminal output.
    print(json.dumps({"mode": report["mode"], "applied": report["applied"], "counts": report["counts"]}))


if __name__ == "__main__":
    main()
