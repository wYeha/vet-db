"""Standalone source retrieval: one embedding, no chat completion or history."""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import embeddings
from ..schemas import VectorSearchRequest, VectorSearchResponse
from ..vectors import VectorError, store

router = APIRouter(prefix="/api/vector-search", tags=["vector-search"])


@router.post("", response_model=VectorSearchResponse)
def vector_search(req: VectorSearchRequest):
    try:
        snapshot = store.get()
        if not embeddings.configured():
            raise VectorError("embedding_not_configured")
        candidates = snapshot.candidates(source_id=req.source_id)
        hits = []
        if candidates:
            query = embeddings.embed_query(req.q, model=snapshot.model)
            hits = snapshot.search(query, req.limit, candidates)
        return VectorSearchResponse(hits=hits, corpus_id=snapshot.corpus_id,
                                    partial_coverage=snapshot.partial_coverage,
                                    degraded=snapshot.partial_coverage,
                                    status="partial" if snapshot.partial_coverage else "ready")
    except VectorError as exc:
        return JSONResponse(status_code=exc.status, content={
            "detail": "Векторный поиск временно недоступен.", "code": exc.code,
            "status": "unavailable", "degraded": True,
        })
