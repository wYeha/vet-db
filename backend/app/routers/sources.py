"""Эндпоинты источников: список, карточка, оглавление, страницы, PDF."""
import sqlite3
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from botocore.exceptions import BotoCoreError, ClientError

from ..db import get_db, like_escape
from .. import s3
from ..schemas import PageDetail, SourceDetail, SourceListItem, TocItem

router = APIRouter(prefix="/api/sources", tags=["sources"])


@router.get("", response_model=List[SourceListItem])
def list_sources(
    q: Optional[str] = None,
    db: sqlite3.Connection = Depends(get_db),
    limit: Annotated[Optional[int], Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    sql = (
        "SELECT id, slug, title, num_pages, "
        "pdf_s3key IS NOT NULL AS has_pdf, source_url FROM sources WHERE 1=1"
    )
    args: list = []
    if q:
        sql += " AND ulower(title) LIKE ulower(?) ESCAPE '\\'"
        args.append(f"%{like_escape(q)}%")
    sql += " ORDER BY title, id"
    if limit is not None or offset:
        sql += " LIMIT ? OFFSET ?"
        args.extend([limit if limit is not None else -1, offset])
    rows = db.execute(sql, args).fetchall()
    return [
        SourceListItem(
            id=r["id"],
            slug=r["slug"],
            title=r["title"],
            num_pages=r["num_pages"],
            has_pdf=bool(r["has_pdf"]),
            source_url=r["source_url"],
        )
        for r in rows
    ]


@router.get("/{source_id}", response_model=SourceDetail)
def get_source(source_id: int, db: sqlite3.Connection = Depends(get_db)):
    r = db.execute(
        "SELECT id, title, num_pages, pdf_s3key, source_url, description "
        "FROM sources WHERE id = ?",
        (source_id,),
    ).fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="source not found")
    has_pdf = r["pdf_s3key"] is not None
    return SourceDetail(
        id=r["id"],
        title=r["title"],
        num_pages=r["num_pages"],
        has_pdf=has_pdf,
        # ссылка на собственный редирект-эндпоинт (сам presign делается там)
        pdf_url=f"/api/sources/{source_id}/pdf" if has_pdf else None,
        source_url=r["source_url"],
        description=r["description"],
    )


@router.get("/{source_id}/toc", response_model=List[TocItem])
def get_toc(
    source_id: int,
    origin: str = "all",
    db: sqlite3.Connection = Depends(get_db),
):
    exists = db.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
    if exists is None:
        raise HTTPException(status_code=404, detail="source not found")
    if origin not in ("all", "curated", "markdown"):
        raise HTTPException(status_code=400, detail="origin must be all|curated|markdown")
    sql = "SELECT title, level, page_index, origin FROM toc WHERE source_id = ?"
    args: list = [source_id]
    if origin != "all":
        sql += " AND origin = ?"
        args.append(origin)
    # NULL page_index (курированные главы без страниц) — в конец, устойчиво к NULL
    sql += " ORDER BY page_index IS NULL, page_index, id"
    rows = db.execute(sql, args).fetchall()
    return [
        TocItem(
            title=r["title"],
            level=r["level"],
            page_index=r["page_index"],
            origin=(r["origin"] if "origin" in r.keys() else "markdown"),
        )
        for r in rows
    ]


@router.get("/{source_id}/pages/{index}", response_model=PageDetail)
def get_page(source_id: int, index: int, db: sqlite3.Connection = Depends(get_db)):
    src = db.execute("SELECT num_pages FROM sources WHERE id = ?", (source_id,)).fetchone()
    if src is None:
        raise HTTPException(status_code=404, detail="source not found")
    row = db.execute(
        "SELECT markdown FROM pages WHERE source_id = ? AND page_index = ?",
        (source_id, index),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="page index out of range")
    # Legacy indexes have no per-page metadata table. Do not mask other SQL errors.
    link = None
    if db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='page_source_urls'"
    ).fetchone():
        link = db.execute(
            "SELECT url, title FROM page_source_urls WHERE source_id=? AND page_index=?",
            (source_id, index),
        ).fetchone()
    return PageDetail(
        source_id=source_id,
        page_index=index,
        markdown=row["markdown"] or "",
        num_pages=src["num_pages"],
        source_url=link["url"] if link else None,
        source_title=link["title"] if link else None,
    )


@router.get("/{source_id}/pdf")
def get_pdf(source_id: int, db: sqlite3.Connection = Depends(get_db)):
    r = db.execute("SELECT pdf_s3key FROM sources WHERE id = ?", (source_id,)).fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="source not found")
    if not r["pdf_s3key"]:
        raise HTTPException(status_code=404, detail="no pdf for this source")
    try:
        url = s3.presign_pdf(r["pdf_s3key"])
    except s3.S3NotConfigured:
        raise HTTPException(status_code=503, detail="S3 is not configured (AK/SK missing)")
    except (BotoCoreError, ClientError):
        raise HTTPException(status_code=502, detail="PDF storage is unavailable") from None
    return RedirectResponse(url, status_code=302)


@router.get("/{source_id}/image")
def get_image(source_id: int, filename: str, db: sqlite3.Connection = Depends(get_db)):
    try:
        s3.image_content_type(filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid image filename") from None
    row = db.execute("SELECT slug FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="source not found")
    try:
        url = s3.presign_image(row["slug"], filename)
    except s3.ImageNotFound:
        raise HTTPException(status_code=404, detail="image not found") from None
    except s3.S3NotConfigured:
        raise HTTPException(status_code=503, detail="S3 is not configured") from None
    except (BotoCoreError, ClientError):
        raise HTTPException(status_code=502, detail="image storage is unavailable") from None
    return RedirectResponse(url, status_code=302)
