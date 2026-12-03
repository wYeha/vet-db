"""
VetAI ingest (M1): строит index.db (SQLite + FTS5) из S3-бакета.
Идемпотентно: пересоздаёт БД с нуля. Ключи S3 — из переменных окружения.

  AK / SK  — access/secret key (обязательно)
  S3_ENDPOINT, S3_BUCKET, S3_REGION — опционально (есть дефолты)

Запуск:  AK=... SK=... python ingest/ingest.py
"""
import os, io, re, json, sqlite3, time, hashlib
from collections import Counter, defaultdict
import boto3, yaml
from botocore.config import Config

ENDPOINT = os.environ.get("S3_ENDPOINT", "https://s3.twcstorage.ru")
BUCKET   = os.environ.get("S3_BUCKET",   "lz810806-ai-data")
REGION   = os.environ.get("S3_REGION",   "ru-1")

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "..", "data", "index.db")

def s3client():
    return boto3.client("s3", endpoint_url=ENDPOINT,
        aws_access_key_id=os.environ["AK"], aws_secret_access_key=os.environ["SK"],
        region_name=REGION, config=Config(signature_version="s3v4",
        retries={"max_attempts": 5}, max_pool_connections=32))

s3 = None

def get_bytes(key):
    global s3
    if s3 is None:
        s3 = s3client()
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()

def get_text(key):
    return get_bytes(key).decode("utf-8", "replace")

def list_all(prefix, delimiter=None):
    global s3
    if s3 is None:
        s3 = s3client()
    pag = s3.get_paginator("list_objects_v2")
    kw = dict(Bucket=BUCKET, Prefix=prefix)
    if delimiter: kw["Delimiter"] = delimiter
    objs, prefixes = [], []
    for page in pag.paginate(**kw):
        objs += [(o["Key"], o["Size"]) for o in page.get("Contents", [])]
        prefixes += [c["Prefix"] for c in page.get("CommonPrefixes", [])]
    return objs, prefixes

# ---------- schema ----------
def build_schema(cx):
    cx.executescript("""
    DROP TABLE IF EXISTS sources;
    DROP TABLE IF EXISTS pages;
    DROP TABLE IF EXISTS toc;
    DROP TABLE IF EXISTS diseases;
    DROP TABLE IF EXISTS pages_fts;
    DROP TABLE IF EXISTS diseases_fts;
    DROP TABLE IF EXISTS page_source_urls;

    CREATE TABLE sources(
      id INTEGER PRIMARY KEY, slug TEXT, title TEXT,
      language TEXT DEFAULT 'ru', num_pages INTEGER, pdf_s3key TEXT,
      source_url TEXT, description TEXT);
    CREATE TABLE pages(
      id INTEGER PRIMARY KEY, source_id INTEGER, page_index INTEGER, markdown TEXT);
    CREATE TABLE toc(
      id INTEGER PRIMARY KEY, source_id INTEGER, title TEXT, level INTEGER,
      page_index INTEGER, origin TEXT DEFAULT 'markdown');
    CREATE TABLE diseases(
      id INTEGER PRIMARY KEY, slug TEXT, species TEXT, name TEXT, data_json TEXT);

    CREATE VIRTUAL TABLE pages_fts USING fts5(
      markdown, source_id UNINDEXED, source_title UNINDEXED, page_index UNINDEXED,
      tokenize='unicode61');
    CREATE VIRTUAL TABLE diseases_fts USING fts5(
      name, body, disease_id UNINDEXED, tokenize='unicode61');
    """)

HEADING = re.compile(r'^(#{1,2})\s+(.+?)\s*#*$', re.M)
def extract_toc(markdown, page_index, out):
    for m in HEADING.finditer(markdown):
        title = m.group(2).strip()
        if 2 <= len(title) <= 120:
            out.append((title, len(m.group(1)), page_index))


if __package__:
    from .article_links import (SLUGS, read_csv, plan_links, insert_links,
                                pages_fingerprint, title_encoding_issues, normalize_title)
    from .sql_dump_parser import DumpParser, DumpError
else:
    from article_links import (SLUGS, read_csv, plan_links, insert_links,
                               pages_fingerprint, title_encoding_issues, normalize_title)
    from sql_dump_parser import DumpParser, DumpError

# ---------- books & articles ----------
def ingest_sources(cx, article_report_path=None):
    _, ds_prefixes = list_all("VetAI/knowledge/data/", delimiter="/")
    src_id = 0; page_id = 0; toc_id = 0
    article_records, article_issues = [], []
    for pref in sorted(ds_prefixes):
        slug = pref.rstrip("/").split("/")[-1]
        if slug == "drugs":            # это таблица препаратов, не читаемый источник
            continue
        objs, _ = list_all(pref)
        if slug in SLUGS:
            for key, _ in sorted(objs):
                if key.lower().endswith(".csv"):
                    try:
                        rows, issues = read_csv(get_bytes(key), key, slug)
                    except Exception:
                        rows, issues = [], [{"csv": key, "slug": slug, "status": "unreadable_csv",
                                           "unparsed_rows": None}]
                    article_records.extend(rows)
                    article_issues.extend(issues)
        jsons = sorted(k for k,_ in objs if k.endswith(".json"))
        mds   = sorted(k for k,_ in objs if k.endswith(".md"))
        pdfs  = [k for k,_ in objs if k.endswith(".pdf")]
        pdf_key = pdfs[0] if pdfs else None
        # заголовок — механически из имени папки (никакой ручной классификации)
        title = slug.replace("_", " ")

        pages = []   # markdown по строке на страницу
        toc_rows = []
        # книга: берём json, где есть ключ "pages" (структурный признак, не метка)
        for jk in jsons:
            try:
                data = json.loads(get_bytes(jk))
            except Exception:
                continue
            if isinstance(data, dict) and data.get("pages"):
                for p in data["pages"]:
                    md = p.get("markdown", "") or ""
                    pages.append(md)
                    extract_toc(md, len(pages) - 1, toc_rows)
        # нет постраничного json, но есть .md → каждый файл = страница (статьи/справка)
        if not pages and mds:
            for k in mds:
                md = get_text(k)
                pages.append(md)
                m = HEADING.search(md)
                art_title = m.group(2).strip() if m else k.split("/")[-1][:80]
                toc_rows.append((art_title, 1, len(pages) - 1))

        if not pages:
            continue
        src_id += 1
        cx.execute("INSERT INTO sources(id,slug,title,num_pages,pdf_s3key) "
                   "VALUES(?,?,?,?,?)", (src_id, slug, title, len(pages), pdf_key))
        cx.executemany("INSERT INTO pages(source_id,page_index,markdown) VALUES(?,?,?)",
                       [(src_id, i, md) for i, md in enumerate(pages)])
        cx.executemany("INSERT INTO pages_fts(markdown,source_id,source_title,page_index) VALUES(?,?,?,?)",
                       [(md, src_id, title, i) for i, md in enumerate(pages)])
        cx.executemany("INSERT INTO toc(source_id,title,level,page_index) VALUES(?,?,?,?)",
                       [(src_id, t, lv, pi) for (t, lv, pi) in toc_rows])
        print(f"  [source] {slug:48s} pages={len(pages):5d} toc={len(toc_rows):4d} pdf={'y' if pdf_key else '-'}")
    # Freshly built pages only: same conservative matcher as the offline CLI.
    before = pages_fingerprint(cx)
    report = plan_links(cx, article_records, article_issues)
    insert_links(cx, report)
    if pages_fingerprint(cx) != before:
        raise RuntimeError("Article metadata changed pages during fresh ingest")
    if article_report_path:
        with open(article_report_path, "w", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
    print("  [article-links]", json.dumps(report["counts"], ensure_ascii=False))
    return src_id

# ---------- diseases (yml) ----------
def ingest_diseases(cx):
    n = 0
    for species, pref in [("avian", "VetAI/knowledge/diagnostics/avian_diseases/list/"),
                          ("swine", "VetAI/knowledge/diagnostics/swine_diseases/list/")]:
        objs, _ = list_all(pref)
        for k, _sz in objs:
            if not k.endswith(".yml"): continue
            try:
                doc = yaml.safe_load(get_text(k))
            except Exception:
                continue
            if not isinstance(doc, dict): continue
            slug = k.split("/")[-1].replace(".yml", "")
            top = doc.get(slug) or next(iter(doc.values()))
            name = (top or {}).get("disease_name", slug) if isinstance(top, dict) else slug
            data_json = json.dumps(top, ensure_ascii=False)
            cx.execute("INSERT INTO diseases(slug,species,name,data_json) VALUES(?,?,?,?)",
                       (slug, species, name, data_json))
            did = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
            cx.execute("INSERT INTO diseases_fts(name,body,disease_id) VALUES(?,?,?)",
                       (name, data_json, did))
            n += 1
    print(f"  [diseases] rows={n}")
    return n

# ---------- ontology: курированные оглавления из source_document.contents ----------
# Дампы: VetAI/database_data/dumps/<hash>/source_document*.sql
# Таблица source_document(id, name, language, contents, created_at), где contents =
# готовое (курированное) оглавление книги — по одной главе на строку. LLM не используется.

# Стабильное соответствие source_document.id -> slug наших книг (курированная карта,
# без модели). Имена в дампе — человекочитаемые (ru/en), slug'и — транслитерация,
# поэтому прямое сравнение строк их не свяжет; id из дампа стабильны.
if __package__:
    from .source_document_map import SDOC_SLUG
else:
    from source_document_map import SDOC_SLUG

CHAP_NUM_RE = re.compile(r'^\s*(\d+(?:\.\d+)*)[.)]?\s+')

# Explicit evidence for the nine translations/subtitles that exact name matching
# cannot verify. Reviewed 2026-12-03 against local SQL and baseline 49e22d2's
# existing curated TOC: every (title,level), including multiplicity, is identical.
# Tuple: (reviewed slug, chapter count, SHA256 of canonical {name,chapters}).
# No document text, credentials, or guessed name aliases are embedded here.
SDOC_REVIEWED_EVIDENCE = {
    2: ("poultry_health_guide", 46, "3893202730feab02b431aa93daa0a17e76a67334d961eb32455bc99b900d2a13"),
    4: ("avian_pathology", 72, "1d922de35230f7a086c78f224e7e51628ae9725f00409fb65b90e043a4fe52be"),
    5: ("pigs_pharmacokinetics_dynamics_antibacterial_drugs", 4, "b5b27eba7b51d5209d46b76b2a0f59a87596932fa3b025322bb18992d7e988ba"),
    6: ("antimicrobial_therapy_handbook", 41, "3beac4536de6c2cc632a70bd859b19f8e0c1f54713f362a31789814aac8a79fd"),
    17: ("pathological_diagnostics_diseases_pigs", 57, "81dfb1872431afcbd6f7c6c5bde01d7094da8621f0e3c40c2b0dc34811d755d9"),
    18: ("sows_practical_guide", 6, "6c89ce1ec5ff206456131b5f58525ed2e48a076c17423919dcc4f79e4b28d591"),
    19: ("fattening_pigs_practical_guide", 4, "eb67377b964b435e68bceb8a8c91eb370cef71669d7c0d38b59d37a73fead601"),
    20: ("pig_breeders_workshop", 7, "749fec7aae24dc84f585d00c40dde0ee77620ea24633611291d82d39761645c5"),
    21: ("modern_pig_farming", 3, "fe374d387cf8dea095635e9c6b0626db05ae3645c3a850496478ccf29ba62c70"),
}

def _norm_name(s):
    return normalize_title(s).replace(" ", "")


def validate_sdoc_map(mapping):
    if (any(type(did) is not int or did <= 0 or not isinstance(slug, str) or
            not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", slug)
            for did, slug in mapping.items()) or len(set(mapping.values())) != len(mapping)):
        raise ValueError("SDOC_SLUG must contain positive IDs and unique valid slugs")


def parse_source_documents(data, name):
    """Strict data parser resolves columns by name; never execute dump SQL.

    A malformed file is withheld in full, including its already parsed rows.
    Unknown remaining row count is explicit, never reported as zero.
    """
    parser = DumpParser(io.BytesIO(data), filename=name)
    rows = []
    try:
        for row in parser:
            values = row.values
            if row.table != "source_document" or row.operation != "insert":
                raise ValueError("not a source_document insert")
            if not {"id", "name", "contents"} <= values.keys():
                raise ValueError("missing named contents column")
            did = values["id"]
            if not isinstance(did, str) or not re.fullmatch(r"[1-9][0-9]*", did):
                raise ValueError("invalid document ID")
            if not isinstance(values["name"], str) or values["contents"] is not None and not isinstance(values["contents"], str):
                raise ValueError("invalid document title/contents")
            rows.append((int(did), values["name"].lstrip("\ufeff").strip(), values["contents"] or ""))
    except (DumpError, ValueError):
        return [], {"file": name, "parsed_rows_discarded": len(rows),
                    "unparsed_rows": None, "unparsed_rows_at_least": 1,
                    "reason": "unsupported_or_malformed_sql"}
    return rows, {"file": name, "parsed_rows": len(rows), "unparsed_rows": 0}

def _parse_contents(contents):
    """contents -> [(title, level)]; level по числовой нумерации, page_index всегда NULL."""
    rows = []
    for raw in contents.replace("\r\n", "\n").split("\n"):
        title = raw.strip()
        if not title:
            continue
        title = title[:200]
        m = CHAP_NUM_RE.match(title)
        level = len(m.group(1).split(".")) if m else 1
        if level > 4:
            level = 4
        rows.append((title, level))
    return rows

def source_document_index(cx):
    validate_sdoc_map(SDOC_SLUG)
    # Sets preserve collisions: duplicate slugs/titles must not overwrite IDs.
    slug2ids, norm2ids, heading2ids = (defaultdict(set) for _ in range(3))
    eligible = set()
    for sid, slug, title in cx.execute("SELECT id, slug, title FROM sources").fetchall():
        # A document for one article is not a curated book TOC for its collection.
        if slug in SLUGS:
            continue
        eligible.add(sid)
        if slug:
            slug2ids[slug].add(sid)
        if title:
            norm2ids[_norm_name(title)].add(sid)
        if slug:
            norm2ids[_norm_name(slug.replace("_", " "))].add(sid)
    for sid, title in cx.execute("SELECT source_id,title FROM toc WHERE origin='markdown'"):
        if sid in eligible:
            heading2ids[_norm_name(title)].add(sid)
    return slug2ids, norm2ids, heading2ids


def document_evidence_digest(name, chapters):
    return hashlib.sha256(json.dumps({"name": name, "chapters": chapters},
        ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def match_source_document(did, name, contents, index, *, allow_reviewed=True):
    """Pure identity check; never uses existing curated TOC as fresh evidence."""
    slug2ids, norm2ids, heading2ids = index
    chapters = _parse_contents(contents)
    if not chapters:
        return None, "empty_contents"
    candidates = norm2ids.get(_norm_name(name), set()) | heading2ids.get(_norm_name(name), set())
    slug = SDOC_SLUG.get(did)
    if slug:
        mapped = slug2ids.get(slug, set())
        if len(mapped) != 1:
            return None, "mapped_slug_missing_or_duplicate"
        if candidates and candidates != mapped:
            return None, "exact_name_conflicts_with_map"
        if candidates == mapped:
            return next(iter(mapped)), "unique_exact_name"
        reviewed = SDOC_REVIEWED_EVIDENCE.get(did)
        if allow_reviewed and reviewed:
            expected_slug, expected_count, expected_digest = reviewed
            if expected_slug != slug:
                return None, "reviewed_map_conflict"
            if len(chapters) == expected_count and document_evidence_digest(name, chapters) == expected_digest:
                return next(iter(mapped)), "reviewed_exact_name_toc_digest"
            return None, "reviewed_evidence_changed"
        return None, "no_independent_exact_name"
    if len(candidates) == 1:
        return next(iter(candidates)), "unique_exact_name"
    return None, "ambiguous_exact_name" if candidates else "no_independent_exact_name"


def prepare_source_documents(cx, documents, *, allow_reviewed=True):
    """Plan all documents before any INSERT; reject whole conflicting groups.

    documents: (file, document_id, name, raw_contents). Exact repeated rows are
    deduplicated. Different names/contents for an ID, or multiple document IDs
    targeting one source, are withheld in full, independent of input order.
    """
    index = source_document_index(cx)
    groups, targets = defaultdict(list), defaultdict(list)
    decisions = []
    for file, did, name, contents in documents:
        groups[did].append((file, name, contents))
    for did, rows in sorted(groups.items()):
        payloads = {(name, contents) for file, name, contents in rows}
        decision = {"document_id": did, "slug": SDOC_SLUG.get(did),
                    "files": sorted({file for file, _, _ in rows}), "input_rows": len(rows)}
        decisions.append(decision)
        if len(payloads) != 1:
            decision.update(status="skipped", reason="conflicting_document_rows")
            continue
        name, contents = next(iter(payloads))
        chapters = _parse_contents(contents)
        sid, reason = match_source_document(did, name, contents, index, allow_reviewed=allow_reviewed)
        decision.update(status="matched" if sid is not None else "skipped", reason=reason,
                        source_id=sid, chapters=len(chapters),
                        evidence_sha256=document_evidence_digest(name, chapters))
        if sid is not None:
            targets[sid].append((did, name, chapters, decision))
    accepted = []
    for sid, rows in sorted(targets.items()):
        if len(rows) != 1:
            for did, name, chapters, decision in rows:
                decision.update(status="skipped", reason="conflicting_source_documents")
            continue
        did, name, chapters, decision = rows[0]
        accepted.append((sid, did, name, chapters))
    return accepted, decisions


def audit_source_documents(cx, paths):
    """Read-only local audit; no native loader/S3, no inserts or schema writes."""
    documents, files = [], []
    for path in sorted(paths, key=str):
        with open(path, "rb") as input_file:
            data = input_file.read()
        rows, stats = parse_source_documents(data, str(path))
        stats["sha256"] = hashlib.sha256(data).hexdigest()
        files.append(stats)
        documents.extend((str(path), did, name, contents) for did, name, contents in rows)
    before, before_decisions = prepare_source_documents(cx, documents, allow_reviewed=False)
    after, after_decisions = prepare_source_documents(cx, documents)
    existing = defaultdict(list)
    for sid, title, level in cx.execute("SELECT source_id,title,level FROM toc WHERE origin='curated' ORDER BY id"):
        existing[sid].append((title, level))
    books = []
    before_ids = {sid for sid, _, _, _ in before}
    after_by_sid = {sid: (did, chapters) for sid, did, _, chapters in after}
    slugs = dict(cx.execute("SELECT id,slug FROM sources"))
    decisions_by_sid = {d["source_id"]: d for d in after_decisions if d["status"] == "matched"}
    before_by_slug = {d["slug"]: d for d in before_decisions if d["slug"]}
    for sid, chapters in sorted(existing.items()):
        match = after_by_sid.get(sid)
        books.append({"source_id": sid, "slug": slugs[sid], "baseline_chapters": len(chapters),
                      "before_retained": sid in before_ids, "after_retained": match is not None,
                      "exact_existing_toc": match is not None and Counter(match[1]) == Counter(chapters),
                      "ordered_existing_toc": match is not None and match[1] == chapters,
                      "before_reason": before_by_slug.get(slugs[sid], {}).get("reason", "unmatched"),
                      "reason": decisions_by_sid.get(sid, {}).get("reason", "unmatched")})
    def totals(plan):
        kept = {sid for sid, _, _, chapters in plan if sid in existing and Counter(chapters) == Counter(existing[sid])}
        return {"retained_books": len(kept), "retained_chapters": sum(len(existing[sid]) for sid in kept),
                "skipped_books": len(existing) - len(kept),
                "skipped_chapters": sum(len(v) for sid, v in existing.items() if sid not in kept)}
    return {"version": 1, "baseline_books": len(existing), "baseline_chapters": sum(map(len, existing.values())),
            "before": totals(before), "after": totals(after), "books": books,
            "files": files, "before_decisions": before_decisions, "after_decisions": after_decisions}


def ingest_ontology(cx):
    objs, _ = list_all("VetAI/database_data/dumps/")
    files = sorted(k for k, _sz in objs if "source_document" in k and k.endswith(".sql"))
    print(f"  source_document files: {len(files)}")

    curated_rows = 0
    matched, unmatched = [], []
    file_stats, encoding_warnings, documents = [], [], []
    for k in files:
        try:
            rows, stats = parse_source_documents(get_bytes(k), k)
        except Exception:
            rows, stats = [], {"file": k, "reason": "read_failed", "unparsed_rows": None}
        file_stats.append(stats)
        for did, name, contents in rows:
            documents.append((k, did, name, contents))
            warning = title_encoding_issues(name)
            if warning:
                encoding_warnings.append({"document_id": did, "warning": warning})
    # No TOC writes before every file/ID/source conflict has been checked.
    accepted, decisions = prepare_source_documents(cx, documents)
    for decision in decisions:
        if decision["status"] != "matched":
            unmatched.append((decision["document_id"], decision["reason"]))
    for sid, did, name, chapters in accepted:
        for title, _ in chapters:
            warning = title_encoding_issues(title)
            if warning:
                encoding_warnings.append({"document_id": did, "warning": warning})
        cx.executemany(
            "INSERT INTO toc(source_id,title,level,page_index,origin) "
            "VALUES(?,?,?,NULL,'curated')",
            [(sid, t, lv) for (t, lv) in chapters])
        curated_rows += len(chapters)
        matched.append((did, name, len(chapters)))

    print(f"  [ontology] matched source_document -> sources: {len(matched)}, "
          f"unmatched: {len(unmatched)}, curated toc rows: {curated_rows}")
    for did, name, n in sorted(matched):
        print(f"     +curated sdoc#{did:<4d} chapters={n:<3d} {name[:60]}")
    if unmatched:
        print(f"     unmatched (первые 10 из {len(unmatched)}): "
              + "; ".join(f"#{d} {nm[:40]}" for d, nm in unmatched[:10]))
    print("  [ontology-parse]", json.dumps({"files": file_stats,
          "unparsed_rows_known": sum(x.get("unparsed_rows") or 0 for x in file_stats),
          "unknown_row_count_files": sum(x.get("unparsed_rows") is None for x in file_stats),
          "encoding_warnings_unmodified": encoding_warnings}, ensure_ascii=False))
    print("  [ontology-mapping]", json.dumps(decisions, ensure_ascii=False))
    return curated_rows

def main():
    t0 = time.time()
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if os.path.exists(DB_PATH): os.remove(DB_PATH)
    cx = sqlite3.connect(DB_PATH)
    build_schema(cx)
    print("== sources (books/articles) ==")
    ingest_sources(cx, os.path.join(os.path.dirname(DB_PATH), "article-links-ingest-report.json"))
    cx.commit()
    print("== ontology: curated toc ==");       ingest_ontology(cx);       cx.commit()
    print("== diseases ==");                   ingest_diseases(cx);       cx.commit()
    # сводка
    print("\n=== SUMMARY (index.db) ===")
    for t in ["sources", "pages", "toc", "diseases"]:
        c = cx.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:14s} {c}")
    print("  toc by origin:",
          dict(cx.execute("SELECT origin,COUNT(*) FROM toc GROUP BY origin").fetchall()))
    cx.close()
    size = os.path.getsize(DB_PATH)/1024/1024
    print(f"\nDB: {DB_PATH}  ({size:.1f} MB)  in {time.time()-t0:.0f}s")

if __name__ == "__main__":
    main()
