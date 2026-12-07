"""Offline synthetic corpus: originals, old links, FTS and vectors are immutable."""
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import socket
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingest import repair_source_metadata as repair
from ingest import article_links as links

BODY = " ".join(f"Poultry evidence item {i} preserves clinical punctuation and word order." for i in range(35))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Network forbidden")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


def record(title="Shared title", body=BODY, url="https://example.invalid/one", row=2):
    return {"slug": "vic_articles_swine", "csv": "vic_articles_swine.csv", "row": row,
            "title": title, "full_title": title, "content": body, "content_html": body,
            "link": url, "csv_sha256": "synthetic"}


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path / "original.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE sources(id INTEGER PRIMARY KEY,slug TEXT,title TEXT,num_pages INTEGER);
        CREATE TABLE pages(id INTEGER PRIMARY KEY,source_id INTEGER,page_index INTEGER,markdown TEXT);
        CREATE TABLE toc(id INTEGER PRIMARY KEY,source_id INTEGER,title TEXT,level INTEGER,page_index INTEGER,origin TEXT,summary TEXT);
        CREATE VIRTUAL TABLE pages_fts USING fts5(markdown);
        CREATE TABLE vectors(id INTEGER PRIMARY KEY,embedding BLOB);
        INSERT INTO vectors VALUES(13,X'00AAFF1070');
        INSERT INTO pages_fts VALUES('FTS preserved');
        INSERT INTO sources VALUES(1,'book','Book',5);
        INSERT INTO sources VALUES(23,'vic_articles_swine','Swine',1);
        INSERT INTO toc VALUES(1,1,'Alpha',1,NULL,'curated','Summary untouched');
        INSERT INTO toc VALUES(2,1,'Beta',1,NULL,'curated',NULL);
        INSERT INTO toc VALUES(3,1,'Alpha',1,1,'markdown',NULL);
        """)
        db.execute(links.SCHEMA)
        db.executemany("INSERT INTO pages VALUES(?,?,?,?)", [
            (1, 1, 0, "# Contents\n# Alpha\n# Beta\nAlpha .... 2\nBeta .... 4"),
            (2, 1, 1, "# Alpha\n" + BODY), (3, 1, 2, "# Noise\n" + BODY),
            (4, 1, 3, "# Beta\n" + BODY),
            (5, 23, 0, "# Shared title\n**Источник:** https://example.invalid/one\n\n## Содержание\n" + BODY),
        ])
        db.commit()
    ontology = tmp_path / "ontology"
    (ontology / "chapters").mkdir(parents=True)
    (ontology / "annotations").mkdir()
    (ontology / "chapters/book.json").write_text(json.dumps({"slug": "book", "chapters": [
        {"title": "Alpha", "start": 1, "method": "fuzzy0.90"}, {"title": "Beta", "start": 3}
    ]}), encoding="utf-8")
    (ontology / "annotations/book.md").write_text(
        "<!-- pages: 1-based -->\n### Alpha (стр 2)\nBody\n### Beta (стр 4)\nBody\n", encoding="utf-8")
    cache = tmp_path / "cache"
    cache.mkdir()
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=["title", "full_title", "link", "content", "content_html"])
    writer.writeheader()
    writer.writerow({k: v for k, v in record().items() if k in writer.fieldnames})
    (cache / "vic_articles_swine.csv").write_text(stream.getvalue(), encoding="utf-8")
    return path, ontology, cache


def open_ro(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def run(corpus, tmp_path, name="report", stage=False):
    path, ontology, cache = corpus
    return repair.audit(path, tmp_path / (name + ".json"), tmp_path / (name + ".db") if stage else None,
                        csv_dir=cache, ontology=ontology, prior_report=tmp_path / "missing.json")


def test_staging_preserves_original_old_urls_fts_vectors_and_all_other_columns(corpus, tmp_path):
    path, _, _ = corpus
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO pages VALUES(6,23,1,'# Existing')")
        db.execute("INSERT INTO page_source_urls VALUES(23,1,'https://example.invalid/old','Old title','Old evidence')")
        db.commit()
    original_bytes = path.read_bytes()
    report = run(corpus, tmp_path, stage=True)
    assert report["state"] == "staged" and report["original_modified"] is False
    assert report["counts"]["article_links_accepted"] == 1
    assert report["counts"]["curated_pages_accepted"] == 2
    assert path.read_bytes() == original_bytes
    assert report["preservation"]["before"] == report["preservation"]["after"]
    with closing(open_ro(path)) as original, closing(open_ro(tmp_path / "report.db")) as staged:
        assert links._existing(staged)[23, 1] == links._existing(original)[23, 1]
        assert staged.execute("SELECT title,page_index,summary FROM toc WHERE origin='curated' ORDER BY id").fetchall() == [
            ("Alpha", 1, "Summary untouched"), ("Beta", 3, None)]
        for table in ("pages", "sources", "pages_fts", "vectors"):
            assert original.execute(f"SELECT * FROM {table}").fetchall() == staged.execute(f"SELECT * FROM {table}").fetchall()
    second = run((tmp_path / "report.db", corpus[1], corpus[2]), tmp_path, name="again")
    assert second["counts"]["article_links_accepted"] == second["counts"]["curated_pages_accepted"] == 0


def test_audit_no_output_never_changes_original_and_open_is_readonly(corpus, tmp_path, monkeypatch):
    before = corpus[0].read_bytes()
    real_connect = sqlite3.connect
    calls = []
    def connect(path, *args, **kwargs):
        calls.append(str(path))
        return real_connect(path, *args, **kwargs)
    monkeypatch.setattr(repair.sqlite3, "connect", connect)
    report = run(corpus, tmp_path)
    assert report["state"] == "audited" and all("?mode=ro" in p for p in calls)
    assert corpus[0].read_bytes() == before and not (tmp_path / "report.db").exists()


def test_duplicate_titles_recovered_only_by_unique_complete_body(corpus):
    with closing(open_ro(corpus[0])) as db:
        rows = [record(), record(body=BODY + " different", url="https://example.invalid/two", row=3)]
        plan = repair.plan_article_links(db, rows)
        assert len(plan["links"]) == 1
        assert json.loads(plan["links"][0]["evidence"])["method"] == "unique_exact_full_body_and_title"


@pytest.mark.parametrize("marker", ["##  Содержание", "##\tСодержание"])
def test_unique_article_marker_whitespace_uses_regex_prefix_boundary(corpus, marker):
    with closing(sqlite3.connect(corpus[0])) as db:
        # This URL belongs to the body, so it must not be checked as metadata.
        body = BODY + " https://example.invalid/body-reference"
        md = "# Shared title\n**Источник:** https://example.invalid/one\n\n" + marker + "\n" + body
        db.execute("UPDATE pages SET markdown=? WHERE source_id=23 AND page_index=0", (md,))
        assert repair.article_page_body(md) == repair.article_body(body)
        plan = repair.plan_article_links(db, [record(body=body)])
        assert len(plan["links"]) == 1
        assert json.loads(plan["links"][0]["evidence"])["embedded_url_agrees"] is True


@pytest.mark.parametrize("body", [BODY[:-1], BODY + " more", BODY.lower(), "short"])
def test_no_fuzzy_substring_weak_or_casefolded_body(corpus, body):
    with closing(open_ro(corpus[0])) as db:
        assert repair.plan_article_links(db, [record(body=body)])["links"] == []


def test_duplicate_body_csv_or_pages_never_choose_first(corpus):
    with closing(sqlite3.connect(corpus[0])) as db:
        assert not repair.plan_article_links(db, [record(), record(row=3)])["links"]
        db.execute("INSERT INTO pages VALUES(6,23,1,?)", ("# Shared title\n## Содержание\n" + BODY,))
        assert not repair.plan_article_links(db, [record()])["links"]


@pytest.mark.parametrize("change", ["title", "embedded_url", "unsafe_url", "old_url_conflict"])
def test_body_identity_does_not_override_conflicts(corpus, change):
    with closing(sqlite3.connect(corpus[0])) as db:
        row = record()
        if change == "title":
            row.update(title="Different", full_title="Different")
        if change == "embedded_url":
            row["link"] = "https://example.invalid/two"
        if change == "unsafe_url":
            row["link"] = "https://example.invalid/one?token=secret"
        if change == "old_url_conflict":
            db.execute("INSERT INTO page_source_urls VALUES(23,1,?,'Immutable','Immutable')", (row["link"],))
        assert not repair.plan_article_links(db, [row])["links"]


def test_image_paths_and_heading_html_are_formatting_but_words_not_removed():
    a = "-\n<h3>Author</h3>\n![](/original.png)\n" + BODY
    b = "-\n## Author\n![](../images/renamed.png)\n" + BODY
    assert repair.article_body(a) == repair.article_body(b)
    assert repair.article_body(a) != repair.article_body(b + " extra")


def test_printed_contents_and_continuations_never_supply_chapter_evidence():
    pages = [(0, "# Contents\n# Unique"), (1, "# Unique\nOther .... 4\nThird .... 9"),
             (2, "# Real chapter\n" + BODY), (3, "```md\n# Code heading\n```"),
             (4, "# Table TOC\n| A | 12 |\n| B | 13 |\n| C | 14 |")]
    headers, excluded = repair.body_headers(pages)
    assert excluded == [0, 1, 4]
    assert [h["title"] for h in headers] == ["Real chapter"]


def test_exact_headers_required_maps_and_annotations_cannot_create_headings(corpus):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("UPDATE pages SET markdown='# Alphaa\nBody' WHERE source_id=1 AND page_index=1")
        plan, _ = repair.plan_toc(db, corpus[1])
        assert [r["title"] for r in plan["updates"]] == ["Beta"]


def test_conflicting_annotation_coordinates_are_unresolved(corpus):
    (corpus[1] / "annotations/book.md").write_text("<!-- pages: 1-based -->\n### Alpha (стр 3)\nBody", encoding="utf-8")
    with closing(open_ro(corpus[0])) as db:
        plan, _ = repair.plan_toc(db, corpus[1])
        assert plan["decisions"][0]["reason"] == "artifact_body_header_disagreement"


def test_duplicate_body_headings_not_disambiguated_by_hints(corpus):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("UPDATE pages SET markdown='# Alpha\nBody' WHERE source_id=1 AND page_index=2")
        plan, _ = repair.plan_toc(db, corpus[1])
        assert plan["decisions"][0]["status"] == "unresolved"


def test_nonmonotonic_book_proposals_rejected_including_existing_anchors(corpus):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("UPDATE toc SET page_index=0 WHERE id=2")
        plan, _ = repair.plan_toc(db, corpus[1])
        assert plan["updates"] == []
        assert plan["decisions"][0]["reason"] == "nonmonotonic_book_sequence"


def test_missing_curated_keeps_real_markdown_toc_and_links(corpus):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("DELETE FROM toc WHERE origin='curated'")
        plan, _ = repair.plan_toc(db, corpus[1])
        assert plan["updates"] == []
        missing = plan["missing_curated"][0]
        assert missing["markdown_toc"][0]["reader_link"] == "/#/source/1?page=1"


def test_encoding_inventory_never_blindly_flips_titles(corpus):
    title = "Привет"
    broken = title.encode("utf-8").decode("cp1251")
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("UPDATE toc SET title=?,page_index=1 WHERE id=1", (broken,))
        inventory = repair.title_inventory(db, [], {1: [{"title": title, "page_index": 1}]})
        assert inventory["corrections_staged"] == 0
        assert inventory["suspects"][0]["authoritative_candidates"] == [title]
        assert db.execute("SELECT title FROM toc WHERE id=1").fetchone()[0] == broken


@pytest.mark.parametrize("target", ["original", "sidecar", "csv", "ontology", "existing", "same_output"])
def test_output_aliases_and_evidence_overwrites_rejected(corpus, tmp_path, target):
    path, ontology, cache = corpus
    report = tmp_path / "safe.json"
    output = tmp_path / "safe.db"
    if target == "original": output = path
    if target == "sidecar": output = Path(str(path) + "-wal")
    if target == "csv": report = cache / "new.json"
    if target == "ontology": output = ontology / "new.db"
    if target == "existing": output.write_bytes(b"existing")
    if target == "same_output": report = output
    before = path.read_bytes()
    with pytest.raises(ValueError):
        repair.audit(path, report, output, csv_dir=cache, ontology=ontology, prior_report=tmp_path / "absent.json")
    assert path.read_bytes() == before


def test_metadata_trigger_aborts_staging_without_original_writes(corpus, tmp_path):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("CREATE TRIGGER unwanted AFTER UPDATE ON toc BEGIN UPDATE vectors SET embedding=X'00'; END")
        db.commit()
    before = corpus[0].read_bytes()
    with pytest.raises(ValueError, match="triggers"):
        run(corpus, tmp_path, stage=True)
    assert corpus[0].read_bytes() == before
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["state"] == "failed"


def test_backup_includes_committed_wal(corpus, tmp_path):
    with closing(sqlite3.connect(corpus[0])) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO vectors VALUES(99,X'00010203')")
        db.commit()
        run(corpus, tmp_path, stage=True)
        with closing(open_ro(tmp_path / "report.db")) as staged:
            assert staged.execute("SELECT embedding FROM vectors WHERE id=99").fetchone() == (bytes.fromhex("00010203"),)
