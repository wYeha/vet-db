"""Catalog retirement against synthetic SQLite only; no network or production writes."""
import ast
from contextlib import closing
import importlib
import inspect
import json
from pathlib import Path
import socket
import sqlite3
import sys
from typing import Annotated

import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ingest import remove_pharma as migration
from app.routers import diseases, search
from app.schemas import SearchHit
from skill import vetdb


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Network access forbidden")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)


@pytest.fixture
def importer(monkeypatch):
    import boto3
    # ingest constructs an S3 client at import time. Never construct a real one.
    monkeypatch.setenv("AK", "offline-test")
    monkeypatch.setenv("SK", "offline-test")
    monkeypatch.setattr(boto3, "client", lambda *a, **k: None)
    return importlib.import_module("ingest.ingest")


@pytest.fixture
def old_index(tmp_path, importer):
    path = tmp_path / "index.db"
    with closing(sqlite3.connect(path)) as db:
        importer.build_schema(db)
        for sid, slug in enumerate(("veterinary_pharmacology", "antimicrobial_therapy",
                                    "anemia_and_drugs_used_in_treatment"), 41):
            db.execute("INSERT INTO sources(id,slug,title,num_pages) VALUES(?,?,?,1)",
                       (sid, slug, slug))
            text = "# Ampicillin\nAmpicillin treatment in textbooks, дозировка ампициллина."
            db.execute("INSERT INTO pages(source_id,page_index,markdown) VALUES(?,0,?)", (sid, text))
            db.execute("INSERT INTO pages_fts VALUES(?,?,?,0)", (text, sid, slug))
            db.execute("INSERT INTO toc(source_id,title,level,page_index) VALUES(?,?,1,0)",
                       (sid, "Ampicillin"))
        db.execute("INSERT INTO diseases VALUES(7,'infection','swine','Infection',?)",
                   (json.dumps({"treatment": "Ampicillin"}),))
        db.execute("INSERT INTO diseases_fts VALUES('Infection','Ampicillin',7)")
        db.executescript("""
            CREATE TABLE preparations(id INTEGER PRIMARY KEY, origin TEXT, trade_name TEXT);
            INSERT INTO preparations VALUES(1,'galen','CatalogOnly'),(2,'drugs','Ampicillin');
            CREATE VIRTUAL TABLE preparations_fts USING fts5(
                trade_name,generic_name,drug_class,target_animals,instruction_md,prep_id UNINDEXED);
            INSERT INTO preparations_fts VALUES('CatalogOnly','','','','Ampicillin',1);
            CREATE TABLE ontology(id INTEGER PRIMARY KEY, source_id INTEGER, title TEXT);
            INSERT INTO ontology VALUES(8,41,'Ampicillin');
            CREATE VIRTUAL TABLE ontology_fts USING fts5(title,source_id UNINDEXED);
            INSERT INTO ontology_fts VALUES('Ampicillin',41);
            CREATE TABLE vector_metadata(key TEXT PRIMARY KEY,value BLOB) WITHOUT ROWID;
            INSERT INTO vector_metadata VALUES('fingerprint',X'001122FF');
            CREATE TABLE preparation_notes(id INTEGER PRIMARY KEY, note TEXT);
            INSERT INTO preparation_notes VALUES(1,'unrelated extension: preserve');
            CREATE VIEW book_titles AS SELECT title FROM sources;
            CREATE INDEX pages_by_source ON pages(source_id,page_index);
        """)
        db.commit()
    return path


def test_backup_drop_and_idempotence_preserve_every_other_table(old_index, tmp_path):
    backup = tmp_path / "backup.db"
    with closing(sqlite3.connect(old_index)) as db:
        original = migration.fingerprint(db, include_catalog=True)
        preserved = migration.fingerprint(db)
    result = migration.remove_pharma(old_index, backup)
    assert result["removed"] == ["preparations_fts", "preparations"]
    with closing(sqlite3.connect(backup)) as db:
        assert migration.fingerprint(db, include_catalog=True) == original
    with closing(sqlite3.connect(old_index)) as db:
        assert migration.fingerprint(db) == preserved
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name IN ('preparations','preparations_fts') OR name GLOB 'preparations_fts_*'").fetchall()
        assert db.execute("SELECT count(*) FROM pages_fts WHERE pages_fts MATCH 'Ampicillin'").fetchone()[0] == 3
        assert db.execute("SELECT data_json FROM diseases WHERE id=7").fetchone()[0] == '{"treatment": "Ampicillin"}'
    assert migration.remove_pharma(old_index, tmp_path / "second.db")["removed"] == []


def test_backup_must_be_new_and_separate(old_index, tmp_path):
    before = old_index.read_bytes()
    with pytest.raises(ValueError, match="separate"):
        migration.remove_pharma(old_index, old_index)
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"keep existing backup")
    with pytest.raises(FileExistsError):
        migration.remove_pharma(old_index, existing)
    assert existing.read_bytes() == b"keep existing backup"
    assert old_index.read_bytes() == before


def test_cli_requires_explicit_db_and_backup(old_index):
    with pytest.raises(SystemExit) as exc:
        migration.main(["--db", str(old_index)])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        migration.main(["--backup", "unused.db"])
    assert exc.value.code == 2


def test_backup_failure_prevents_drop(old_index, tmp_path, monkeypatch):
    original = migration.fingerprint
    def fail_backup(db, **kwargs):
        raise RuntimeError("backup fingerprint failure")
    monkeypatch.setattr(migration, "fingerprint", fail_backup)
    with pytest.raises(RuntimeError, match="backup fingerprint"):
        migration.remove_pharma(old_index, tmp_path / "backup.db")
    with closing(sqlite3.connect(old_index)) as db:
        assert "preparations" in original(db, include_catalog=True)["tables"]


def test_failed_preservation_check_rolls_back_drop(old_index, tmp_path, monkeypatch):
    original = migration.fingerprint
    calls = 0
    def changed(db, **kwargs):
        nonlocal calls
        result = original(db, **kwargs)
        if not kwargs.get("include_catalog"):
            calls += 1
            if calls == 2:
                result["tables"]["pages"]["sha256"] = "unexpected change"
        return result
    monkeypatch.setattr(migration, "fingerprint", changed)
    with pytest.raises(RuntimeError, match="rolled back"):
        migration.remove_pharma(old_index, tmp_path / "backup.db")
    with closing(sqlite3.connect(old_index)) as db:
        assert db.execute("SELECT count(*) FROM preparations").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM preparations_fts").fetchone()[0] == 1


def test_offline_ingest_excludes_only_catalog_and_keeps_drug_books(importer, monkeypatch):
    slugs = ["drugs", "veterinary_pharmacology", "antimicrobial_therapy",
             "anemia_and_drugs_used_in_treatment"]
    visited = []
    def listing(prefix, delimiter=None):
        visited.append(prefix)
        if prefix == "VetAI/knowledge/data/":
            return [], [f"{prefix}{slug}/" for slug in slugs]
        assert "/drugs/" not in prefix and "/galen/" not in prefix
        if prefix.startswith("VetAI/knowledge/diagnostics/"):
            return [(prefix + "infection.yml", 1)], []
        return [(prefix + "book.md", 1)], []
    monkeypatch.setattr(importer, "list_all", listing)
    monkeypatch.setattr(importer, "get_text", lambda key:
                        "infection:\n  disease_name: Infection\n  treatment: Ampicillin\n"
                        if key.endswith(".yml") else "# Ampicillin\nAmpicillin treatment")
    with closing(sqlite3.connect(":memory:")) as db:
        importer.build_schema(db)
        assert importer.ingest_sources(db) == 3
        assert importer.ingest_diseases(db) == 2
        assert db.execute("SELECT slug FROM sources ORDER BY slug").fetchall() == [(s,) for s in sorted(slugs[1:])]
        assert db.execute("SELECT count(*) FROM pages_fts WHERE pages_fts MATCH 'Ampicillin'").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM diseases_fts WHERE diseases_fts MATCH 'Ampicillin'").fetchone()[0] == 2
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'preparations%'").fetchall()


@pytest.mark.parametrize("migrated", [False, True])
def test_search_keeps_book_pharma_text_and_diseases_without_catalog(old_index, tmp_path, migrated):
    if migrated:
        migration.remove_pharma(old_index, tmp_path / "backup.db")
    test_app = FastAPI()
    test_app.include_router(search.router)
    test_app.include_router(diseases.router)
    with closing(sqlite3.connect(old_index, check_same_thread=False)) as db:
        db.row_factory = sqlite3.Row
        def find(q="Ampicillin", scope="all"):
            return search.search(q=q, scope=scope, source_id=None, mode="keyword", limit=20, db=db)
        for scope, types in [("all", {"page", "disease"}), ("books", {"page"}), ("diseases", {"disease"})]:
            assert {h.type for h in find(scope=scope)} == types
        assert {h.source_id for h in find(scope="books")} == {41, 42, 43}
        assert find(q="CatalogOnly") == []
        # Exercise the actual Query validation used by FastAPI, without sockets.
        query = inspect.signature(search.search).parameters["scope"].default
        with pytest.raises(ValidationError):
            TypeAdapter(Annotated[str, query]).validate_python("pharma")
        assert diseases.list_diseases(species=None, db=db)[0].id == 7
        assert diseases.get_disease(7, db=db).data == {"treatment": "Ampicillin"}
        assert "/api/preparations" not in test_app.openapi()["paths"]


def test_main_no_longer_mounts_catalog():
    # Inspect the actual registration without importing main (history init).
    tree = ast.parse((ROOT / "backend/app/main.py").read_text(encoding="utf-8"))
    modules = [n.value.args[0].value.id for n in tree.body
               if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
               and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "include_router"]
    assert "preparations" not in modules
    assert {"search", "sources", "diseases"} <= set(modules)
    assert not (ROOT / "backend/app/routers/preparations.py").exists()
    with pytest.raises(ValidationError):
        SearchHit(type="preparation", ref_id=1)


@pytest.mark.parametrize("args", [["preparations"], ["preparation", "1"],
                                  ["search", "Ampicillin", "--scope", "pharma"]])
def test_skill_rejects_retired_calls(args, monkeypatch):
    monkeypatch.setattr(vetdb, "urlopen", lambda *a, **k: pytest.fail("Retired command reached API"))
    with pytest.raises(SystemExit) as exc:
        vetdb.main(args)
    assert exc.value.code == 2


def test_skill_still_searches_drugs_in_books(monkeypatch):
    import io
    import json
    calls = []
    monkeypatch.setenv("VETDB_API_KEY", "test-key")
    monkeypatch.setenv("VETDB_API_BASE", "http://api.example")
    def opened(request, timeout):
        calls.append(request)
        return io.BytesIO(b'{"results":[]}')
    monkeypatch.setattr(vetdb, "urlopen", opened)
    vetdb.main(["search", "Ampicillin", "--limit", "5"])
    assert calls[0].full_url == "http://api.example/api/v1/retrieve"
    assert json.loads(calls[0].data) == {"query": "Ampicillin", "limit": 5}
