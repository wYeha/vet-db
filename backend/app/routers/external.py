"""Versioned read-only retrieval contract for independent agent projects."""
import html
import os
import re
import sqlite3
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import api_access, llm, retrieval, vectors
from ..db import get_db
from ..schemas import ChatUsage

router = APIRouter(prefix="/api/v1", tags=["agent-api"], dependencies=[Depends(api_access.authenticate)])


def api_db():
    try:
        yield from get_db()
    except sqlite3.Error:
        raise HTTPException(503, "Knowledge index unavailable") from None


class RetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=10, strict=True)

    @field_validator("query")
    @classmethod
    def clean_query(cls, value):
        if not value.strip():
            raise ValueError("Query must not be blank")
        return value.strip()


class Fragment(BaseModel):
    source_id: int
    source_title: str | None = None
    page_index: int
    page_number: int
    text: str
    chapter_title: str | None = None
    url: str | None = None
    page_api: str
    retrieval_method: Literal["fts", "vector", "hybrid"] | None = None
    rerank_score: float | None = None
    precise: bool | None = None


class RetrieveResponse(BaseModel):
    request_id: str
    query: str
    status: Literal["ok", "no_results", "degraded"]
    results: list[Fragment]
    warnings: list[str]
    corpus_version: str
    usage: ChatUsage


def plain(text):
    # Strip trusted mark wrappers BEFORE unescaping OCR's escaped literal HTML.
    decoded = html.unescape(re.sub(r"</?mark>", "", text or "", flags=re.I))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", decoded)).strip()


def public_url(path):
    return os.environ.get("VETAI_PUBLIC_API_BASE_URL", "").rstrip("/") + path


def reader_url(source_id, page_index):
    base = os.environ.get("VETAI_READER_BASE_URL", "").rstrip("/")
    return f"{base}/#/source/{source_id}?page={page_index}" if base else None


@router.post("/retrieve", response_model=RetrieveResponse)
def retrieve(body: RetrieveRequest, project=Depends(api_access.authenticate)):
    request_id = api_access.acquire(project, body.query)
    outcome = "error"
    try:
        with api_access.keep_alive(request_id):
            hits, usage, warnings, version = retrieval.search(body.query)
        results = []
        for hit in hits[:body.limit]:
            if hit.source_id is None or hit.page_index is None or hit.precise is False:
                if "unverified_fragment_omitted" not in warnings:
                    warnings.append("unverified_fragment_omitted")
                continue
            results.append(dict(source_id=hit.source_id, source_title=hit.source_title,
                                page_index=hit.page_index, page_number=hit.page_index + 1,
                                text=plain(hit.snippet), chapter_title=hit.title,
                                url=reader_url(hit.source_id, hit.page_index),
                                page_api=public_url(f"/api/v1/sources/{hit.source_id}/pages/{hit.page_index}?" + urlencode({"corpus_version":version})),
                                retrieval_method=hit.retrieval_method, rerank_score=hit.rerank_score,
                                precise=hit.precise))
        outcome = "degraded" if warnings else "ok" if results else "no_results"
        return dict(request_id=request_id, query=body.query, status=outcome, results=results,
                    warnings=warnings, corpus_version=version, usage=usage.model_dump())
    except llm.LLMError:
        raise HTTPException(502, "Search provider unavailable") from None
    except sqlite3.Error:
        raise HTTPException(503, "Knowledge index unavailable") from None
    finally:
        try:
            api_access.finish(request_id, outcome)
        except (OSError, sqlite3.Error, ValueError):
            pass  # lease expires even after a process/storage failure


@router.get("/sources")
def sources(limit: int = 20, offset: int = 0, db=Depends(api_db)):
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(422, "Invalid pagination")
    rows = db.execute("SELECT id,slug,title,num_pages FROM sources ORDER BY id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    total = db.execute("SELECT count(*) FROM sources").fetchone()[0]
    return dict(items=[dict(r) for r in rows], total=total, limit=limit, offset=offset)


@router.get("/sources/{source_id}")
def source(source_id: int, db=Depends(api_db)):
    row = db.execute("SELECT id,slug,title,num_pages,description FROM sources WHERE id=?", (source_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Source not found")
    return dict(row)


@router.get("/sources/{source_id}/pages/{page_index}")
def page(source_id: int, page_index: int, corpus_version: str | None = None, db=Depends(api_db)):
    if not db.in_transaction:
        db.execute("BEGIN")
    version = vectors.index_fingerprint(db)
    if corpus_version is not None and corpus_version != version:
        raise HTTPException(409, "Corpus changed; retrieve fresh citations")
    row = db.execute("SELECT p.markdown,s.num_pages,s.title FROM pages p JOIN sources s ON s.id=p.source_id "
                     "WHERE p.source_id=? AND p.page_index=?", (source_id, page_index)).fetchone()
    if row is None:
        raise HTTPException(404, "Page not found")
    original_url = None
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='page_source_urls' AND type='table'").fetchone()
    if exists:
        link = db.execute("SELECT url FROM page_source_urls WHERE source_id=? AND page_index=?", (source_id, page_index)).fetchone()
        original_url = link[0] if link else None
    return dict(source_id=source_id, source_title=row["title"], page_index=page_index, page_number=page_index+1,
                markdown=row["markdown"], num_pages=row["num_pages"], source_url=original_url,
                url=reader_url(source_id,page_index), corpus_version=version)


@router.get("/sources/{source_id}/toc")
def toc(source_id: int, db=Depends(api_db)):
    if db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone() is None:
        raise HTTPException(404, "Source not found")
    rows = db.execute("SELECT title,level,page_index,origin FROM toc WHERE source_id=? "
                      "ORDER BY page_index IS NULL,page_index,id", (source_id,)).fetchall()
    return [dict(r) for r in rows]
