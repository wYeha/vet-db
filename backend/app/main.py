"""FastAPI-приложение VetAI: REST поверх index.db (SPEC §4)."""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import config, history
from .routers import chat, conversations, diseases, ontology, search, sources, vector_search, evaluations
from . import embeddings, vectors
from .frontend_app import install_frontend


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Importing app must never create/open a writable database.
    history.init_schema()
    yield


app = FastAPI(title="VetAI Knowledge Base API", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(sources.router)
app.include_router(search.router)
app.include_router(diseases.router)
app.include_router(chat.router)
app.include_router(conversations.router)
app.include_router(ontology.router)
app.include_router(vector_search.router)
app.include_router(evaluations.router)


@app.get("/api/health")
def health():
    vector_status = "ready"
    try:
        vectors.store.get()
    except vectors.VectorError as exc:
        vector_status = exc.code
    return {
        "status": "ok",
        "db_exists": os.path.exists(config.DB_PATH),
        "history_db_exists": os.path.exists(config.HISTORY_DB_PATH),
        "s3_configured": bool(config.S3_ACCESS_KEY and config.S3_SECRET_KEY),
        "llm_configured": config.LLM_CONFIGURED,
        "vector_enabled": config.VECTOR_SEARCH_ENABLED,
        "vector_configured": embeddings.configured(),
        "vector_index_ready": vector_status == "ready",
        "vector_status": vector_status,
    }


# Hash-router SPA, after API routes; no mount when the frontend is not built.
install_frontend(app)
