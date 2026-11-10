import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, embeddings
from app.routers import vector_search as route
from app.schemas import VectorSearchRequest
from test_vectors import corpus, unit
from test_embeddings import embedding_config, response, transport


@pytest.fixture
def client(corpus, embedding_config, monkeypatch):
    monkeypatch.setattr(route, "store", corpus[2])
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app)


def test_endpoint_links_snippet_and_no_chat_requirements(client, monkeypatch):
    calls = []
    monkeypatch.setattr(config, "LLM_CONFIGURED", False)
    transport(monkeypatch, lambda req: (calls.append(req) or httpx.Response(200, json=response(unit()))))
    res = client.post("/api/vector-search", json={"q": "query", "limit": 2})
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "partial" and data["degraded"]
    assert [h["chunk_id"] for h in data["hits"]] == [3, 1]
    assert data["hits"][1]["page_index"] == 0
    assert "&lt;img" in data["hits"][0]["snippet"]
    assert "answer" not in data and "usage" not in data
    assert len(calls) == 1 and calls[0].url.path.endswith("/embeddings")


@pytest.mark.parametrize("body", [{"q": " "}, {"q": "x" * 2001}, {"q": "x", "limit": 0},
    {"q": "x", "limit": 51}, {"q": "x", "source_id": -1}, {"query": "x"}])
def test_invalid_input_no_http(client, monkeypatch, body):
    transport(monkeypatch, lambda req: pytest.fail("unexpected HTTP"))
    assert client.post("/api/vector-search", json=body).status_code == 422


def test_empty_filter_no_http(client, monkeypatch):
    transport(monkeypatch, lambda req: pytest.fail("unexpected HTTP"))
    res = client.post("/api/vector-search", json={"q": "query", "source_id": 999})
    assert res.status_code == 200 and res.json()["hits"] == []


@pytest.mark.parametrize("setting,value,code", [("VECTOR_SEARCH_ENABLED", False, "vector_disabled"),
    ("VECTOR_DB_PATH", "missing-vector-fixture.db", "vector_index_absent"),
    ("EMBEDDING_API_KEY", "", "embedding_not_configured"),
    ("EMBEDDING_DAILY_BUDGET_RUB", 0, "embedding_not_configured")])
def test_not_ready_no_http(client, monkeypatch, setting, value, code):
    transport(monkeypatch, lambda req: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr(config, setting, value)
    res = client.post("/api/vector-search", json={"q": "query"})
    assert res.status_code == 503 and res.json()["code"] == code


@pytest.mark.parametrize("provider,expected", [(429, 429), (500, 502)])
def test_safe_provider_status(client, monkeypatch, provider, expected):
    transport(monkeypatch, lambda req: httpx.Response(provider, text="secret body query"))
    res = client.post("/api/vector-search", json={"q": "query"})
    assert res.status_code == expected
    assert "secret body" not in res.text and "test-secret" not in res.text


def test_direct_endpoint_offline(corpus, embedding_config, monkeypatch):
    # Runnable without an event loop as well as through the ASGI tests above.
    monkeypatch.setattr(route, "store", corpus[2])
    transport(monkeypatch, lambda req: httpx.Response(200, json=response(unit())))
    result = route.vector_search(VectorSearchRequest(q="query", limit=1))
    assert result.hits[0].page_index == 3
