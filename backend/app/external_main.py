"""External entrypoint: exposes ONLY authenticated v1 knowledge tools."""
from contextlib import asynccontextmanager
from fastapi import FastAPI
from . import api_access
from .routers.external import router


@asynccontextmanager
async def lifespan(app):
    api_access.init_schema()
    yield


app = FastAPI(title="VetAI Agent API", version="1.0.0", lifespan=lifespan)
app.include_router(router)


@app.get("/health")
def health():
    return {"status": "ok", "service": "vetai-agent-api"}
