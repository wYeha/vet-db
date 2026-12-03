"""Sources router with an isolated app and in-memory DB; no main/lifespan/history."""
from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import sys
from unittest.mock import patch
from typing import get_type_hints

import pytest
from fastapi import FastAPI, HTTPException
from pydantic import TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}), patch("dotenv.load_dotenv", side_effect=AssertionError(".env forbidden")):
    from backend.app.routers import sources
    from backend.app.db import get_db
from ingest import article_links


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("Network forbidden"))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("Network forbidden"))


@pytest.fixture
def endpoint():
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.row_factory = sqlite3.Row
        db.create_function("ulower", 1, lambda s: s.lower() if isinstance(s, str) else s)
        db.executescript("""
            CREATE TABLE sources(id INTEGER PRIMARY KEY,slug,title,num_pages,pdf_s3key,source_url,description);
            CREATE TABLE pages(id INTEGER PRIMARY KEY,source_id,page_index,markdown);
            INSERT INTO sources VALUES(7,'birds','Same',2,NULL,'https://collection.invalid',NULL);
            INSERT INTO sources VALUES(3,'pigs','Same',1,NULL,NULL,NULL);
            INSERT INTO sources VALUES(9,'book','Язык_100%',1,'book.pdf',NULL,NULL);
            INSERT INTO pages VALUES(1,7,0,'# Article'),(2,7,1,'Next page'),(3,3,0,'Book');
        """)
        app = FastAPI()
        app.include_router(sources.router)
        app.dependency_overrides[get_db] = lambda: db
        yield db, app


def test_legacy_db_without_metadata_does_not_fall_back_to_collection_url(endpoint):
    db, _ = endpoint
    response = sources.get_page(7, 0, db)
    assert response.model_dump() == {"source_id": 7, "page_index": 0, "markdown": "# Article",
                               "num_pages": 2, "source_url": None, "source_title": None}
    assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='page_source_urls'").fetchone()


def test_page_url_is_for_this_page_and_source_only(endpoint):
    db, _ = endpoint
    db.execute(article_links.SCHEMA)
    db.execute("INSERT INTO page_source_urls VALUES(7,0,'https://article.invalid/bird','Bird title','{}')")
    data = sources.get_page(7, 0, db).model_dump()
    assert data["source_url"] == "https://article.invalid/bird" and data["source_title"] == "Bird title"
    for sid, pi in ((7, 1), (3, 0)):
        assert sources.get_page(sid, pi, db).source_url is None
    assert sources.get_source(7, db).source_url == "https://collection.invalid"


@pytest.mark.parametrize("sid,pi", [(999, 0), (7, 999), (7, -1)])
def test_unknown_source_or_page_is_still_404(endpoint, sid, pi):
    with pytest.raises(HTTPException) as exc:
        sources.get_page(sid, pi, endpoint[0])
    assert exc.value.status_code == 404


def test_pagination_optional_stable_and_offset_without_limit(endpoint):
    db, app = endpoint
    assert [s.id for s in sources.list_sources(db=db)] == [3, 7, 9]
    assert [s.id for s in sources.list_sources(db=db, limit=1, offset=1)] == [7]
    assert [s.id for s in sources.list_sources(db=db, offset=1)] == [7, 9]
    assert sources.list_sources(db=db, offset=99) == []
    params = app.openapi()["paths"]["/api/sources"]["get"]["parameters"]
    assert {p["name"]: p["required"] for p in params} == {"q": False, "limit": False, "offset": False}


@pytest.mark.parametrize("name,value", [("limit", 0), ("limit", -1), ("limit", 501), ("offset", -1), ("offset", "no")])
def test_pagination_bounds(endpoint, name, value):
    annotation = get_type_hints(sources.list_sources, include_extras=True)[name]
    with pytest.raises(ValidationError):
        TypeAdapter(annotation).validate_python(value)


def test_filter_and_pagination_preserve_unicode_literal_query(endpoint):
    db = endpoint[0]
    assert [s.id for s in sources.list_sources(q="язык_100%", db=db, limit=1)] == [9]
    assert sources.list_sources(q="' OR 1=1 --", db=db) == []


def test_page_metadata_table_errors_are_not_silently_hidden(endpoint):
    db, _ = endpoint
    db.execute("CREATE TABLE page_source_urls(source_id,page_index)")
    with pytest.raises(sqlite3.OperationalError):
        sources.get_page(7, 0, db)
