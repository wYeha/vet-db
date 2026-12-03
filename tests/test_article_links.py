"""Synthetic SQLite/CSV and mocked native ingest. Never load .env or use S3."""
import csv
from contextlib import closing
import io
import json
from pathlib import Path
import socket
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ingest import article_links as links
from ingest import ingest as loader

BODY = " ".join(f"clinical{i} evidence regarding poultry diagnosis and prevention." for i in range(20))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*a, **k):
        pytest.fail("Network forbidden")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(loader, "s3client", denied)


def csv_bytes(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=["link", "content", "full_title", "title", "content_html"])
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def record(title="Bird disease", url="https://articles.invalid/bird", body="", **kwargs):
    return {"title": title, "full_title": title, "link": url, "content": body,
            "content_html": "", **kwargs}


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path / "index.db"
    with closing(sqlite3.connect(path)) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title,num_pages) VALUES(7,'vic_articles_avian','Birds',2)")
        db.executemany("INSERT INTO pages(source_id,page_index,markdown) VALUES(7,?,?)",
                       [(0, "# Bird disease\n" + BODY), (1, "# Other disease\nDifferent body")])
        db.execute("INSERT INTO sources(id,slug,title,num_pages) VALUES(8,'book','Book',1)")
        db.execute("INSERT INTO pages(source_id,page_index,markdown) VALUES(8,0,'# Bird disease')")
        db.execute("INSERT INTO pages_fts VALUES('sample',7,'Birds',0)")
        db.execute("CREATE TABLE vector_metadata(value BLOB)")
        db.execute("INSERT INTO vector_metadata VALUES(X'00AA')")
        db.commit()
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record()]))
    return path, cache


def run(corpus, tmp_path, *, apply=False, name="report", **kwargs):
    path, cache = corpus
    return links.import_links(path, cache, tmp_path / (name + ".json"), apply=apply,
                              backup_path=tmp_path / (name + ".db") if apply else None, **kwargs)


def table_snapshot(db):
    return {name: db.execute('SELECT * FROM "' + name + '"').fetchall()
            for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name != 'page_source_urls'")}


def test_default_dry_run_never_changes_db_or_csv(corpus, tmp_path):
    path, cache = corpus
    before = path.read_bytes()
    csv_before = (cache / "vic_articles_avian.csv").read_bytes()
    report = run(corpus, tmp_path)
    assert report["mode"] == "dry-run" and report["applied"] is False
    assert report["counts"]["links_to_add"] == 1
    assert report["pages_before"] == report["pages_after"]
    assert path.read_bytes() == before
    assert (cache / "vic_articles_avian.csv").read_bytes() == csv_before
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["mode"] == "dry-run"
    assert not (tmp_path / "report.db").exists()


def test_backup_apply_preserves_all_other_tables_and_idempotent(corpus, tmp_path):
    path, _ = corpus
    with closing(sqlite3.connect(path)) as db:
        original = table_snapshot(db)
    report = run(corpus, tmp_path, apply=True)
    assert report["applied"]
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(tmp_path / "report.db")) as backup:
        assert table_snapshot(db) == table_snapshot(backup) == original
        assert not backup.execute("SELECT name FROM sqlite_schema WHERE name='page_source_urls'").fetchone()
        row = db.execute("SELECT source_id,page_index,url,title,evidence FROM page_source_urls").fetchone()
        assert row[:4] == (7, 0, "https://articles.invalid/bird", "Bird disease")
        assert json.loads(row[4])["methods"] == ["unique_title"]
    second = run(corpus, tmp_path, apply=True, name="second")
    assert second["counts"]["existing"] == 1 and second["links"] == []


def test_backup_includes_committed_wal(corpus, tmp_path):
    path, _ = corpus
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("INSERT INTO pages(source_id,page_index,markdown) VALUES(7,2,'WAL page')")
        writer.commit()
        run(corpus, tmp_path, apply=True)
        with closing(sqlite3.connect(tmp_path / "report.db")) as backup:
            assert backup.execute("SELECT markdown FROM pages WHERE source_id=7 AND page_index=2").fetchone() == ("WAL page",)


def test_full_title_matches_named_columns_not_ordinal(corpus, tmp_path):
    path, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([
        record("Other disease", "https://articles.invalid/other"),
        record("Different short label", full_title="BIRD—disease"),
    ]))
    report = run(corpus, tmp_path)
    assert {(x["page_index"], x["url"]) for x in report["links"]} == {
        (0, "https://articles.invalid/bird"), (1, "https://articles.invalid/other")}


def test_exact_strong_body_with_unmatched_title(corpus, tmp_path):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record("Unknown", body=BODY)]))
    report = run(corpus, tmp_path)
    assert json.loads(report["links"][0]["evidence"])["methods"] == ["exact_strong_body"]


@pytest.mark.parametrize("body", ["Different body", BODY[:250], BODY + " more"])
def test_no_weak_fuzzy_short_or_substring_body(corpus, tmp_path, body):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record("Bird diseas", body=body)]))
    report = run(corpus, tmp_path)
    assert report["links"] == [] and report["counts"]["unmatched"] == 1


def test_duplicate_csv_titles_never_choose_row(corpus, tmp_path):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([
        record(), record(url="https://articles.invalid/different")]))
    report = run(corpus, tmp_path)
    assert report["links"] == [] and report["counts"]["ambiguous"] == 2


def test_duplicate_page_titles_and_conflicting_evidence(corpus, tmp_path):
    path, cache = corpus
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE pages SET markdown='# Bird disease\nDifferent body' WHERE source_id=7 AND page_index=1")
        db.commit()
    assert run(corpus, tmp_path)["counts"]["ambiguous"] == 1
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE pages SET markdown=? WHERE source_id=7 AND page_index=1", ("# Other disease\n" + BODY,))
        db.commit()
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record(body=BODY)]))
    assert run(corpus, tmp_path, name="conflicting")["links"] == []


def test_multiple_urls_per_page_and_one_url_for_two_pages_rejected(corpus, tmp_path):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([
        record(), record("Other disease", "https://ARTICLES.invalid:443/bird#anchor")]))
    report = run(corpus, tmp_path)
    assert report["counts"]["url_conflict"] == 2 and report["links"] == []


def test_distinct_csv_records_targeting_one_page_are_reported_not_double_inserted(corpus, tmp_path):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([
        record(), record("Unknown title", body=BODY)]))
    report = run(corpus, tmp_path, apply=True)
    assert report["counts"]["row_conflict"] == 2 and report["links"] == []


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,test", "//host/article", "ftp://host/x",
                                 "https://user:pass@host/x", "https://host:invalid/x", "https://host/\nx",
                                 "https://host/x?X-Amz-Signature=secret", " https://host/x", "https:///x"])
def test_unsafe_urls_reported(corpus, tmp_path, url):
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record(url=url)]))
    report = run(corpus, tmp_path)
    assert report["links"] == [] and report["counts"]["invalid_url"] == 1
    assert url not in json.dumps(report["rows"])


def test_existing_url_conflict_preserved(corpus, tmp_path):
    path, _ = corpus
    with closing(sqlite3.connect(path)) as db:
        db.execute(links.SCHEMA)
        db.execute("INSERT INTO page_source_urls VALUES(7,0,'https://articles.invalid/old','Old','{}')")
        db.commit()
    report = run(corpus, tmp_path, apply=True)
    assert report["counts"]["url_conflict"] == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT url FROM page_source_urls").fetchone()[0].endswith("/old")


def test_apply_requires_backup_and_outputs_must_be_new(corpus, tmp_path):
    path, cache = corpus
    before = path.read_bytes()
    with pytest.raises(ValueError, match="backup"):
        links.import_links(path, cache, tmp_path / "report.json", apply=True)
    for output in (path, cache / "vic_articles_avian.csv"):
        with pytest.raises(ValueError, match="separate"):
            links.import_links(path, cache, output)
    (tmp_path / "report.db").write_bytes(b"old backup")
    with pytest.raises(ValueError, match="separate"):
        run(corpus, tmp_path, apply=True)
    assert path.read_bytes() == before


def test_rollback_on_page_mutation_and_backup_precedes_insert(corpus, tmp_path, monkeypatch):
    path, _ = corpus
    original = links.insert_links
    def mutate(db, report):
        with closing(sqlite3.connect(tmp_path / "report.db")) as backup:
            assert backup.execute("SELECT markdown FROM pages WHERE source_id=7 AND page_index=0").fetchone()[0].startswith("# Bird")
        original(db, report)
        db.execute("UPDATE pages SET markdown='changed'")
    monkeypatch.setattr(links, "insert_links", mutate)
    with pytest.raises(RuntimeError, match="Pages changed"):
        run(corpus, tmp_path, apply=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT markdown FROM pages WHERE source_id=7 AND page_index=0").fetchone()[0].startswith("# Bird")
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name='page_source_urls'").fetchone()
    failure = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert failure["state"] == "rolled_back" and failure["applied"] is False


def test_failed_backup_prevents_metadata_mutation(corpus, tmp_path):
    path, cache = corpus
    with pytest.raises(OSError):
        links.import_links(path, cache, tmp_path / "failed.json", apply=True,
                           backup_path=tmp_path / "missing-parent" / "backup.db")
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name='page_source_urls'").fetchone()
    failure = json.loads((tmp_path / "failed.json").read_text(encoding="utf-8"))
    assert failure["state"] == "rolled_back" and failure["applied"] is False


def test_preservation_failure_rolls_back_other_tables(corpus, tmp_path, monkeypatch):
    path, _ = corpus
    original = links.insert_links
    def mutate(db, report):
        original(db, report)
        db.execute("DELETE FROM vector_metadata")
    monkeypatch.setattr(links, "insert_links", mutate)
    with pytest.raises(RuntimeError, match="Non-metadata tables changed"):
        run(corpus, tmp_path, apply=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM vector_metadata").fetchone() == (bytes.fromhex("00AA"),)


def test_csv_big_fields_malformed_rows_and_unknown_files(tmp_path):
    data = csv_bytes([record(content_html="<p>" + "x" * 140000 + "</p>")])
    rows, issues = links.read_csv(data, "file.csv", "vic_articles_avian")
    assert len(rows) == 1 and not issues
    rows, issues = links.read_csv(b'title,full_title,link\na,b,c,extra\n', "bad.csv", "vic_articles_avian")
    assert not rows and issues[0]["status"] == "unparsed_row"
    rows, issues = links.read_csv(b'title,title,link\na,b,c\n', "bad.csv", "vic_articles_avian")
    assert not rows and issues[0]["status"] == "unparsed_csv"
    (tmp_path / "unknown.csv").write_bytes(data)
    assert links.local_inputs(tmp_path)[1][0]["status"] == "unknown_csv_source"


def test_standard_csv_quoting_with_html_quotes_after_sampling_window():
    body = ("Clinical findings, prevention and treatment\n" * 500 +
            '<a href="https://articles.invalid/ref">quoted HTML</a>\nLast line')
    data = csv_bytes([record(body=body, content_html=body), record("Next article")])
    rows, issues = links.read_csv(data, "synthetic.csv", "vic_articles_avian")
    assert not issues and len(rows) == 2
    assert rows[0]["content"] == rows[0]["content_html"] == body
    assert rows[0]["link"] == "https://articles.invalid/bird"
    assert rows[1]["title"] == "Next article"


def test_mojibake_only_reported(corpus, tmp_path):
    value = "Птица".encode("utf-8").decode("cp1251")
    assert links.title_encoding_issues(value) == "reversible_encoding_candidate_unmodified"
    assert links.title_encoding_issues("Bird disease") is None
    assert links.title_encoding_issues("Loss \ufffd") == "replacement_character"
    _, cache = corpus
    (cache / "vic_articles_avian.csv").write_bytes(csv_bytes([record(value)]))
    note = run(corpus, tmp_path)["rows"][0]
    assert note["title"] == value and note["status"] == "unmatched" and note["encoding_warning"]


def test_fresh_ingest_uses_same_matching_on_mocked_s3(monkeypatch, tmp_path):
    pref = "VetAI/knowledge/data/vic_articles_avian/"
    objects = {pref + "article.md": ("# Bird disease\n" + BODY).encode(),
               pref + "vicgroup_articles.csv": csv_bytes([record()])}
    def listing(prefix, delimiter=None):
        return ([], [pref]) if delimiter else ([(k, len(v)) for k, v in objects.items()], [])
    monkeypatch.setattr(loader, "list_all", listing)
    monkeypatch.setattr(loader, "get_bytes", objects.__getitem__)
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        loader.ingest_sources(db, tmp_path / "fresh.json")
        assert db.execute("SELECT source_id,page_index,url FROM page_source_urls").fetchall() == [(1, 0, "https://articles.invalid/bird")]
        assert db.execute("SELECT markdown FROM pages").fetchone()[0] == "# Bird disease\n" + BODY
    del objects[pref + "vicgroup_articles.csv"]
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        loader.ingest_sources(db, tmp_path / "missing.json")
        assert not db.execute("SELECT * FROM page_source_urls").fetchall()
    assert json.loads((tmp_path / "missing.json").read_text(encoding="utf-8"))["counts"]["missing_csv"] == 1


def test_cli_default_is_dry_run(corpus, tmp_path, capsys):
    path, cache = corpus
    assert links.main(["--db", str(path), "--csv-dir", str(cache), "--report", str(tmp_path / "cli.json")]) is None
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"


def test_sql_columns_by_name_and_unparsed_file_count():
    sql = b"INSERT INTO public.source_document (contents,created_at,name,id,language) VALUES ('1. Chapter',NULL,'Book',2,'en');"
    rows, report = loader.parse_source_documents(sql, "synthetic.sql")
    assert rows == [(2, "Book", "1. Chapter")] and report["unparsed_rows"] == 0
    rows, report = loader.parse_source_documents(sql + b" INSERT INTO source_document (id,name) VALUES (3,'Broken');", "synthetic.sql")
    assert not rows and report["parsed_rows_discarded"] == 1
    assert report["unparsed_rows"] is None and report["unparsed_rows_at_least"] == 1


@pytest.mark.parametrize("mapping", [{0: "book"}, {1: "book", 2: "book"}, {1: "../book"}, {True: "book"}])
def test_sdoc_map_validation(mapping):
    with pytest.raises(ValueError, match="SDOC_SLUG"):
        loader.validate_sdoc_map(mapping)


def test_ontology_map_requires_independent_identity_and_no_collisions(monkeypatch):
    sql = b"INSERT INTO source_document (id,name,contents) VALUES (2,'Wrong book','1. Chapter');"
    monkeypatch.setattr(loader, "list_all", lambda *a, **k: ([("source_document.sql", 1)], []))
    monkeypatch.setattr(loader, "get_bytes", lambda key: sql)
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(1,'poultry_health_guide','Book')")
        assert loader.ingest_ontology(db) == 0
        sql = b"INSERT INTO source_document (id,name,contents) VALUES (2,'Book','1. Chapter');"
        assert loader.ingest_ontology(db) == 1
        db.execute("DELETE FROM toc")
        db.execute("INSERT INTO sources(id,slug,title) VALUES(3,'different','Book')")
        assert loader.ingest_ontology(db) == 0


def document_sql(did, name, contents):
    quote = lambda s: "'" + s.replace("'", "''") + "'"
    return f"INSERT INTO source_document (id,name,contents) VALUES ({did},{quote(name)},{quote(contents)});".encode()


def set_reviewed_evidence(monkeypatch, name="Translated document", contents="1. Chapter"):
    evidence = {2: ("poultry_health_guide", len(loader._parse_contents(contents)),
                    loader.document_evidence_digest(name, loader._parse_contents(contents)))}
    monkeypatch.setattr(loader, "SDOC_REVIEWED_EVIDENCE", evidence)
    return name, contents


def test_reviewed_evidence_requires_exact_name_toc_digest_and_unique_slug(monkeypatch):
    name, contents = set_reviewed_evidence(monkeypatch)
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'poultry_health_guide','Book')")
        index = loader.source_document_index(db)
        assert loader.match_source_document(2, name, contents, index, allow_reviewed=False) == (None, "no_independent_exact_name")
        assert loader.match_source_document(2, name, contents, index) == (7, "reviewed_exact_name_toc_digest")
        # No existing curated TOC is present: the evidence also works for fresh
        # indexes. A changed document must not inherit the reviewed identity.
        for changed_name, changed_contents in ((name + " changed", contents), (name, contents + "\n2. New chapter")):
            assert loader.match_source_document(2, changed_name, changed_contents, index) == (None, "reviewed_evidence_changed")
        db.execute("INSERT INTO sources(id,slug,title) VALUES(8,'poultry_health_guide','Other')")
        assert loader.match_source_document(2, name, contents, loader.source_document_index(db)) == (None, "mapped_slug_missing_or_duplicate")


def test_reviewed_evidence_cannot_override_conflicting_exact_name(monkeypatch):
    name, contents = set_reviewed_evidence(monkeypatch)
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'poultry_health_guide','Book')")
        db.execute("INSERT INTO sources(id,slug,title) VALUES(8,'other',?)", (name,))
        assert loader.match_source_document(2, name, contents, loader.source_document_index(db)) == (None, "exact_name_conflicts_with_map")


@pytest.mark.parametrize("between_files", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_sdoc_rows_excluded_before_any_insert(monkeypatch, capsys, between_files, reverse):
    versions = [document_sql(2, "Book", "1. Alpha"), document_sql(2, "Book", "1. Beta")]
    if reverse:
        versions.reverse()
    objects = ({"source_document_a.sql": versions[0], "source_document_b.sql": versions[1]}
               if between_files else {"source_document_a.sql": b"\n".join(versions)})
    objects["source_document_ok.sql"] = document_sql(1, "Independent", "1. Retained")
    monkeypatch.setattr(loader, "list_all", lambda *a, **k: ([(k, len(v)) for k, v in reversed(list(objects.items()))], []))
    read = set()
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'poultry_health_guide','Book')")
        db.execute("INSERT INTO sources(id,slug,title) VALUES(8,'peisak_disease_of_pigs','Independent')")
        def get_bytes(key):
            assert not db.execute("SELECT 1 FROM toc WHERE origin='curated'").fetchone()
            read.add(key)
            return objects[key]
        monkeypatch.setattr(loader, "get_bytes", get_bytes)
        assert loader.ingest_ontology(db) == 1
        assert read == set(objects)
        assert db.execute("SELECT source_id,title FROM toc WHERE origin='curated'").fetchall() == [(8, "1. Retained")]
    assert "conflicting_document_rows" in capsys.readouterr().out


@pytest.mark.parametrize("between_files", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_identical_sdoc_rows_deduplicated(monkeypatch, between_files, reverse):
    row = document_sql(2, "Book", "1. Chapter")
    objects = ({"source_document_a.sql": row, "source_document_b.sql": row}
               if between_files else {"source_document_a.sql": row + b"\n" + row})
    keys = list(objects)
    if reverse:
        keys.reverse()
    monkeypatch.setattr(loader, "list_all", lambda *a, **k: ([(k, len(objects[k])) for k in keys], []))
    monkeypatch.setattr(loader, "get_bytes", objects.__getitem__)
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'poultry_health_guide','Book')")
        assert loader.ingest_ontology(db) == 1
        assert db.execute("SELECT source_id,title FROM toc WHERE origin='curated'").fetchall() == [(7, "1. Chapter")]


def test_two_document_ids_targeting_one_source_are_withheld_in_any_order():
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'book','Book')")
        rows = [("a.sql", 98, "Book", "1. Alpha"), ("b.sql", 99, "Book", "1. Beta")]
        for documents in (rows, list(reversed(rows))):
            accepted, decisions = loader.prepare_source_documents(db, documents)
            assert not accepted
            assert {d["reason"] for d in decisions} == {"conflicting_source_documents"}


def test_individual_article_is_not_collection_curated_toc():
    with closing(sqlite3.connect(":memory:")) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'vic_articles_avian','Bird collection')")
        db.execute("INSERT INTO toc(source_id,title,origin) VALUES(7,'Article title','markdown')")
        rows = [("articles.sql", 98, "Article title", "1. Article section")]
        accepted, decisions = loader.prepare_source_documents(db, rows)
        assert not accepted and decisions[0]["reason"] == "no_independent_exact_name"


def test_local_sdoc_audit_uses_readonly_db_and_compares_baseline(tmp_path, monkeypatch):
    name, contents = set_reviewed_evidence(monkeypatch)
    path = tmp_path / "index.db"
    sql = tmp_path / "source_document.sql"
    sql.write_bytes(document_sql(2, name, contents))
    with closing(sqlite3.connect(path)) as db:
        loader.build_schema(db)
        db.execute("INSERT INTO sources(id,slug,title) VALUES(7,'poultry_health_guide','Book')")
        db.execute("INSERT INTO toc(source_id,title,level,origin) VALUES(7,'1. Chapter',1,'curated')")
        db.commit()
    before = path.read_bytes()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        report = loader.audit_source_documents(db, [sql])
    assert report["before"]["retained_books"] == 0
    assert report["after"]["retained_books"] == report["after"]["retained_chapters"] == 1
    assert report["books"][0]["exact_existing_toc"] is True
    assert path.read_bytes() == before
