import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import httpx
import numpy as np
import pytest

from app import config, embeddings
from test_vectors import unit


@pytest.fixture
def embedding_config(tmp_path, monkeypatch):
    for key, value in {
        "EMBEDDING_BASE_URL": "https://provider.invalid/v1", "EMBEDDING_API_KEY": "test-secret",
        "EMBEDDING_MODEL": "qwen/qwen3-embedding-4b", "EMBEDDING_TIMEOUT": 15,
        "EMBEDDING_INSTRUCTION_PREFIX": "", "EMBEDDING_DAILY_BUDGET_RUB": 100.0,
        "EMBEDDING_RUB_PER_1K_TOKENS": 1.0, "EMBEDDING_DAILY_REQUEST_LIMIT": 100,
        "EMBEDDING_BUDGET_DB_PATH": str(tmp_path / "budget.db"), "EMBEDDING_CACHE_SIZE": 2,
    }.items():
        monkeypatch.setattr(config, key, value)
    embeddings._cache.clear()
    yield
    embeddings._cache.clear()


def response(vector=None, usage=True):
    body = {"model": config.EMBEDDING_MODEL, "data": [{"embedding": (unit(3, 4) if vector is None else vector).tolist()}]}
    if usage:
        body["usage"] = {"total_tokens": 3}
    return body


def transport(monkeypatch, handler):
    real = httpx.Client
    monkeypatch.setattr(embeddings.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_payload_normalization_cache_and_no_usage(embedding_config, monkeypatch):
    calls = []
    def handle(req):
        calls.append(req)
        assert str(req.url) == "https://provider.invalid/v1/embeddings"
        assert json.loads(req.content) == {"input": "query", "model": config.EMBEDDING_MODEL, "encoding_format": "float"}
        assert req.headers["authorization"] == "Bearer test-secret"
        assert req.extensions["timeout"]["read"] == 15
        return httpx.Response(200, json=response(usage=False))
    transport(monkeypatch, handle)
    first = embeddings.embed_query(" query ")
    assert first[:2] == pytest.approx([.6, .8])
    assert embeddings.embed_query("query") is first
    assert len(calls) == 1
    with sqlite3.connect(config.EMBEDDING_BUDGET_DB_PATH) as cx:
        attempts, reserved, actual = cx.execute("SELECT attempts,reserved_rub,actual_tokens FROM embedding_budget_daily").fetchone()
    assert attempts == 1 and reserved > 0 and actual == 0


@pytest.mark.parametrize("status,code", [(401, "embedding_provider_error"), (429, "embedding_provider_rate_limit"), (500, "embedding_provider_error")])
def test_provider_errors_safe_no_retries(embedding_config, monkeypatch, status, code):
    calls = []
    transport(monkeypatch, lambda req: (calls.append(req) or httpx.Response(status, text="SECRET query")))
    with pytest.raises(embeddings.EmbeddingError) as exc:
        embeddings.embed_query("query")
    assert exc.value.code == code
    assert "SECRET" not in str(exc.value) and "test-secret" not in str(exc.value)
    assert len(calls) == 1


@pytest.mark.parametrize("body", [b"bad json", {"model": "wrong", "data": []},
    response(np.zeros(2559)), response(unit(0, 0)), response(unit(float("nan"))),
    response(unit(float("inf"))), {"model": "qwen/qwen3-embedding-4b", "data": [{"embedding": [True] * 2560}]}])
def test_invalid_response(embedding_config, monkeypatch, body):
    # Encode NaN manually because httpx intentionally rejects NaN in its json= helper.
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    transport(monkeypatch, lambda req: httpx.Response(200, content=content))
    with pytest.raises(embeddings.EmbeddingError, match="response_invalid"):
        embeddings.embed_query("query")


def test_timeout_single_reservation(embedding_config, monkeypatch):
    calls = []
    def handle(req):
        calls.append(req)
        raise httpx.ReadTimeout("sensitive", request=req)
    transport(monkeypatch, handle)
    with pytest.raises(embeddings.EmbeddingError, match="network_error"):
        embeddings.embed_query("query")
    assert len(calls) == 1


@pytest.mark.parametrize("failure,code", [
    ("timeout", "embedding_network_error"),
    ("rate_limit", "embedding_provider_rate_limit"),
])
def test_failed_attempt_keeps_reservation_and_next_request_stays_offline(
    embedding_config, monkeypatch, failure, code,
):
    monkeypatch.setattr(config, "EMBEDDING_DAILY_REQUEST_LIMIT", 1)
    calls = []

    def handle(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("sensitive provider details", request=request)
        return httpx.Response(429, text="sensitive provider details")

    transport(monkeypatch, handle)
    with pytest.raises(embeddings.EmbeddingError) as first:
        embeddings.embed_query("query")
    assert first.value.code == code
    with pytest.raises(embeddings.EmbeddingError, match="embedding_budget_exceeded"):
        embeddings.embed_query("query")
    assert len(calls) == 1 and not embeddings._cache
    with sqlite3.connect(config.EMBEDDING_BUDGET_DB_PATH) as cx:
        attempts, reserved, actual = cx.execute(
            "SELECT attempts,reserved_rub,actual_tokens FROM embedding_budget_daily"
        ).fetchone()
    assert attempts == 1 and reserved > 0 and actual == 0


@pytest.mark.parametrize("setting,value", [("EMBEDDING_DAILY_BUDGET_RUB", 0), ("EMBEDDING_RUB_PER_1K_TOKENS", 0),
    ("EMBEDDING_API_KEY", ""), ("EMBEDDING_MODEL", "chat-model")])
def test_unconfigured_never_calls_http(embedding_config, monkeypatch, setting, value):
    monkeypatch.setattr(config, setting, value)
    transport(monkeypatch, lambda req: pytest.fail("unexpected network"))
    with pytest.raises(embeddings.EmbeddingError, match="not_configured"):
        embeddings.embed_query("query")


def test_length_and_prefix_before_network(embedding_config, monkeypatch):
    transport(monkeypatch, lambda req: pytest.fail("unexpected network"))
    for query in (" ", "a" * 2001, "😀" * 2001):
        with pytest.raises(embeddings.EmbeddingError, match="input_invalid"):
            embeddings.embed_query(query)
    monkeypatch.setattr(config, "EMBEDDING_INSTRUCTION_PREFIX", "x" * 8192)
    with pytest.raises(embeddings.EmbeddingError, match="input_invalid"):
        embeddings.embed_query("q")


def test_concurrent_budget_reservations_and_utc_rollover(embedding_config, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_DAILY_REQUEST_LIMIT", 3)
    monkeypatch.setattr(embeddings, "_today", lambda: "2026-01-01")
    def attempt(_):
        try:
            embeddings.reserve(100)
            return True
        except embeddings.EmbeddingError as exc:
            assert exc.code == "embedding_budget_exceeded"
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(20))) == 3
    monkeypatch.setattr(embeddings, "_today", lambda: "2026-01-02")
    reservation = embeddings.reserve(100)
    embeddings.account(reservation, 101)
    with pytest.raises(embeddings.EmbeddingError, match="budget_exceeded"):
        embeddings.reserve(1)


def test_ruble_budget_and_bounded_cache(embedding_config, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_DAILY_BUDGET_RUB", .1)
    embeddings.reserve(100)
    with pytest.raises(embeddings.EmbeddingError, match="budget_exceeded"):
        embeddings.reserve(1)
    monkeypatch.setattr(config, "EMBEDDING_DAILY_BUDGET_RUB", 100)
    calls = []
    transport(monkeypatch, lambda req: (calls.append(req) or httpx.Response(200, json=response())))
    for q in ("a", "b", "c", "a"):
        embeddings.embed_query(q)
    assert len(calls) == 4 and len(embeddings._cache) == 2


def test_large_embedding_is_unit_vector_in_query_cache(embedding_config, monkeypatch):
    calls = []
    large = np.full(2560, 1e37, dtype=np.float32)
    transport(monkeypatch, lambda req: (calls.append(req) or httpx.Response(200, json=response(large))))
    first = embeddings.embed_query("large vector")
    cached = embeddings.embed_query("large vector")
    assert first is cached and len(calls) == 1
    assert len(embeddings._cache) == 1 and next(iter(embeddings._cache.values())) is cached
    assert np.isfinite(cached).all() and not cached.flags.writeable
    assert np.linalg.norm(cached.astype(np.float64)) == pytest.approx(1, abs=1e-7)
    np.testing.assert_allclose(cached, 1 / np.sqrt(2560), rtol=1e-7)


def test_provider_model_capitalization_accepted(embedding_config, monkeypatch):
    body = response()
    body.update(model="Qwen/Qwen3-Embedding-4B", object="list", provider="RouterAI", id="mock-response")
    calls = []
    transport(monkeypatch, lambda req: (calls.append(req) or httpx.Response(200, json=body)))
    result = embeddings.embed_query("provider spelling")
    assert result.shape == (2560,) and np.isfinite(result).all()
    assert result[:2] == pytest.approx([.6, .8])
    assert np.linalg.norm(result.astype(np.float64)) == pytest.approx(1)
    assert embeddings.embed_query("provider spelling") is result and len(calls) == 1
    assert json.loads(calls[0].content)["model"] == "qwen/qwen3-embedding-4b"


@pytest.mark.parametrize("provider_model", ["Qwen/Qwen3-Embedding-8B", "Qwen3-Embedding-4B",
    "Qwen/Qwen3-Embedding-4B:free", None, 123])
def test_other_provider_model_or_non_string_rejected(embedding_config, monkeypatch, provider_model):
    body = response()
    body["model"] = provider_model
    transport(monkeypatch, lambda req: httpx.Response(200, json=body))
    with pytest.raises(embeddings.EmbeddingError, match="embedding_response_invalid"):
        embeddings.embed_query("wrong provider model")
    assert not embeddings._cache


def test_provider_capitalization_does_not_relax_dimension_check(embedding_config, monkeypatch):
    body = response(np.ones(2559))
    body["model"] = "Qwen/Qwen3-Embedding-4B"
    transport(monkeypatch, lambda req: httpx.Response(200, json=body))
    with pytest.raises(embeddings.EmbeddingError, match="embedding_response_invalid"):
        embeddings.embed_query("wrong dimension")
    assert not embeddings._cache
