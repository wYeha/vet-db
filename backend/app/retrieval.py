"""Stateless adapter to the exact retrieval pipeline used by the UI."""
from . import config, vectors, llm_budget
import html
from .db import connection
from .relevance import passage
from .routers import chat
from .schemas import ChatUsage
from fastapi import HTTPException


def search(question):
    if not config.LLM_CONFIGURED:
        raise HTTPException(503, "Search provider is not configured")
    usage, collected, warnings = ChatUsage(), {}, []
    with connection() as db:
        db.execute("BEGIN")
        corpus_version = vectors.index_fingerprint(db)
        try:
            chat._run_ontology(db, question, [], usage, collected, warnings, hybrid=True)
        except llm_budget.LLMBudgetExceeded:
            raise HTTPException(429, "Service LLM budget exceeded") from None
        except llm_budget.LLMBudgetError:
            raise HTTPException(503, "Service LLM budget unavailable") from None
        # Return evidence from this same corpus snapshot, not an annotation or
        # a short UI snippet whose window may omit the relevant information.
        for hit in collected.values():
            if hit.source_id is None or hit.page_index is None or hit.precise is False:
                continue
            row = db.execute("SELECT markdown FROM pages WHERE source_id=? AND page_index=?",
                             (hit.source_id, hit.page_index)).fetchone()
            if row and row[0]:
                hit.snippet = html.escape(passage(row[0], question, 1800))
            else:
                hit.precise = False
    return list(collected.values()), usage, warnings, corpus_version
