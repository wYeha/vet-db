"""Offline reranker contract and persistent budget tests; no project DB access."""
import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import httpx
import pytest

from app import config, reranking


_REAL_CLIENT = httpx.Client


@pytest.fixture(autouse=True)
def rerank_config(tmp_path, monkeypatch):
    settings = {
        "RERANK_BASE_URL": "https://provider.invalid/api/v1",
        "RERANK_API_KEY": "test-secret",
        "RERANK_MODEL": "cohere/rerank-5-fast",
        "RERANK_TIMEOUT": 15, "RERANK_ENABLED": True,
        "RERANK_MAX_DOCUMENTS": 24, "RERANK_MAX_DOCUMENT_CHARS": 2200,
        "RERANK_MAX_TOTAL_CHARS": 44000,
        "RERANK_BUDGET_DB_PATH": str(tmp_path / "rerank.db"),
        "RERANK_DAILY_BUDGET_RUB": 100,
        "RERANK_RUB_PER_1K_TOKENS": 1,
        "RERANK_DAILY_REQUEST_LIMIT": 100,
    }
    for name in reranking._PROTECTED_PATHS:
        settings[name] = str(tmp_path / (name.lower() + ".db"))
    for name, value in settings.items():
        monkeypatch.setattr(config, name, value, raising=False)
    mock_http(monkeypatch, lambda _: pytest.fail("unexpected HTTP request"))


def mock_http(monkeypatch, handler):
    monkeypatch.setattr(reranking.httpx, "Client", lambda **kw: _REAL_CLIENT(
        transport=httpx.MockTransport(handler), **kw))


def response(scores=(.4, .8)):
    return {"results": [{"index": i, "relevance_score": score}
                        for i, score in enumerate(scores)]}


def ledger_rows():
    cx = sqlite3.connect(config.RERANK_BUDGET_DB_PATH)
    try:
        return cx.execute("SELECT day_utc,attempts,reserved_nanorub FROM rerank_budget_daily ORDER BY day_utc").fetchall()
    finally:
        cx.close()


def test_payload_full_result_stable_ties_and_reservation_before_http(monkeypatch):
    calls = []

    def handle(req):
        calls.append(req)
        assert str(req.url) == "https://provider.invalid/api/v1/rerank"
        assert req.headers["authorization"] == "Bearer test-secret"
        assert req.extensions["timeout"]["read"] == 15
        assert json.loads(req.content) == {
            "model": "cohere/rerank-5-fast", "query": "кот",
            "documents": ["а", "б", "в"], "top_n": 3,
        }
        assert ledger_rows()[0][1] == 1  # visible to a different connection
        body = {"results": [{"index": 2, "relevance_score": 1},
                            {"index": 1, "relevance_score": .5},
                            {"index": 0, "relevance_score": .5}],
                "usage": {"total_tokens": 1}}
        return httpx.Response(200, json=body)

    mock_http(monkeypatch, handle)
    assert reranking.rank("кот", ["а", "б", "в"]) == [(2, 1.), (0, .5), (1, .5)]
    assert len(calls) == 1
    # UTF-8 bytes, repeated query and framing; reported usage does not refund.
    estimated = 3 * len("кот".encode()) + 3 * len("а".encode()) + 64 * 4
    assert ledger_rows()[0][2] == estimated * 1_000_000


@pytest.mark.parametrize("body", [
    b"bad JSON", b"null", b"[]", b"{}", b'{"results":null}',
    b'{"results":{}}', b'{"results":[]}', b'{"results":[null,null]}',
    b'{"results":[],"results":[]}',
    b'{"results":[{"index":0,"index":1,"relevance_score":0.4},{"index":1,"relevance_score":0.8}]}',
    {"results": [{"index": 0, "relevance_score": .4}]},
    {"results": [{"index": 0, "relevance_score": .4}] * 2},
    {"results": [{"index": 0, "relevance_score": .4}, {"index": 1}]},
    {"results": [{"relevance_score": .4}, {"index": 1, "relevance_score": .8}]},
])
def test_malformed_response_rejected(monkeypatch, body):
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=content))
    with pytest.raises(reranking.RerankError, match="rerank_response_invalid"):
        reranking.rank("q", ["a", "b"])
    assert ledger_rows()[0][1] == 1


@pytest.mark.parametrize("field,value", [
    ("index", True), ("index", False), ("index", "0"), ("index", 0.),
    ("index", -1), ("index", 2), ("index", None),
    ("relevance_score", True), ("relevance_score", False),
    ("relevance_score", "0.5"), ("relevance_score", None),
    ("relevance_score", -.001), ("relevance_score", 1.001),
    ("relevance_score", float("nan")), ("relevance_score", float("inf")),
    ("relevance_score", -float("inf")),
])
def test_invalid_indices_and_scores(monkeypatch, field, value):
    body = response()
    body["results"][0][field] = value
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=json.dumps(body).encode()))
    with pytest.raises(reranking.RerankError, match="rerank_response_invalid"):
        reranking.rank("q", ["a", "b"])


def test_zero_one_scores_are_floats_and_no_usage_required(monkeypatch):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=response((0, 1))))
    result = reranking.rank("q", ["a", "b"])
    assert result == [(1, 1.), (0, 0.)]
    assert all(type(score) is float for _, score in result)


@pytest.mark.parametrize("failure,code", [
    ("timeout", "rerank_network_error"), ("json", "rerank_response_invalid"),
    (401, "rerank_provider_error"), (429, "rerank_provider_rate_limit"),
    (500, "rerank_provider_error"), (302, "rerank_provider_error"),
])
def test_failures_sanitized_no_retries_no_refunds(monkeypatch, failure, code):
    monkeypatch.setattr(config, "RERANK_DAILY_REQUEST_LIMIT", 1)
    calls = []

    def handle(req):
        calls.append(req)
        if failure == "timeout":
            raise httpx.ReadTimeout("test-secret sensitive provider URL/body", request=req)
        if failure == "json":
            return httpx.Response(200, content=b"test-secret sensitive response")
        return httpx.Response(failure, text="test-secret sensitive response",
                              headers={"Location": "https://redirect.invalid/secret"})

    mock_http(monkeypatch, handle)
    with pytest.raises(reranking.RerankError) as error:
        reranking.rank("sensitive query", ["sensitive document"])
    assert str(error.value) == code and error.value.code == code
    assert error.value.__cause__ is None
    with pytest.raises(reranking.RerankError, match="rerank_budget_exceeded"):
        reranking.rank("q", ["a"])
    assert len(calls) == 1 and ledger_rows()[0][1] == 1 and ledger_rows()[0][2] > 0


@pytest.mark.parametrize("setting,value", [
    ("RERANK_ENABLED", False), ("RERANK_ENABLED", "false"),
    ("RERANK_API_KEY", "bad\nkey"), ("RERANK_MODEL", ""),
    ("RERANK_TIMEOUT", float("nan")), ("RERANK_TIMEOUT", 0),
    ("RERANK_DAILY_BUDGET_RUB", 0), ("RERANK_RUB_PER_1K_TOKENS", 0),
    ("RERANK_DAILY_REQUEST_LIMIT", True), ("RERANK_MAX_DOCUMENTS", 0),
    ("RERANK_BASE_URL", "https://user:password@provider.invalid/v1"),
    ("RERANK_BASE_URL", "https://provider.invalid/v1?secret=yes"),
])
def test_bad_configuration_stays_offline(monkeypatch, tmp_path, setting, value):
    monkeypatch.setattr(config, setting, value)
    with pytest.raises(reranking.RerankError):
        reranking.rank("q", ["a"])
    assert not (tmp_path / "rerank.db").exists()


@pytest.mark.parametrize("query,documents", [
    ("", ["a"]), (" ", ["a"]), (None, ["a"]), ("q" * 4001, ["a"]),
    ("q", "text"), ("q", [None]), ("q", [""]), ("q", ["x" * 2201]),
    ("q", ["a"] * 25), ("q", ["a" * 2200] * 21),
    ("\ud800", ["a"]), ("q", ["\ud800"]),
])
def test_invalid_input_never_reserves(tmp_path, query, documents):
    with pytest.raises(reranking.RerankError, match="rerank_input_invalid"):
        reranking.rank(query, documents)
    assert not (tmp_path / "rerank.db").exists()


def test_long_query_and_empty_batch(monkeypatch, tmp_path):
    assert reranking.rank("q", []) == []
    assert not (tmp_path / "rerank.db").exists()
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=response((.3,))))
    assert reranking.rank("q" * 4000, ["a"]) == [(0, .3)]


@pytest.mark.parametrize("name", reranking._PROTECTED_PATHS)
def test_budget_never_writes_protected_paths(monkeypatch, tmp_path, name):
    protected = tmp_path / "protected.db"
    protected.write_bytes(b"untouched sentinel")
    monkeypatch.setattr(config, name, str(protected))
    monkeypatch.setattr(config, "RERANK_BUDGET_DB_PATH", str(protected))
    with pytest.raises(reranking.RerankError, match="rerank_budget_path_invalid"):
        reranking.rank("q", ["a"])
    assert protected.read_bytes() == b"untouched sentinel"


def test_budget_rejects_hard_link_to_protected_db(monkeypatch, tmp_path):
    protected, alias = tmp_path / "protected.db", tmp_path / "alias.db"
    protected.write_bytes(b"untouched sentinel")
    try:
        os.link(protected, alias)
    except OSError:
        pytest.skip("hard links unavailable")
    monkeypatch.setattr(config, "DB_PATH", str(protected))
    monkeypatch.setattr(config, "RERANK_BUDGET_DB_PATH", str(alias))
    with pytest.raises(reranking.RerankError, match="rerank_budget_path_invalid"):
        reranking.rank("q", ["a"])
    assert protected.read_bytes() == b"untouched sentinel"


@pytest.mark.parametrize("limit_by", ["requests", "rubles"])
def test_atomic_concurrent_limit_and_utc_rollover(monkeypatch, limit_by):
    monkeypatch.setattr(reranking, "_today", lambda: "2026-01-01")
    if limit_by == "requests":
        monkeypatch.setattr(config, "RERANK_DAILY_REQUEST_LIMIT", 3)
    else:
        # A one-byte query/document reserves exactly 130 byte-tokens * 1 RUB/1K.
        monkeypatch.setattr(config, "RERANK_DAILY_BUDGET_RUB", .39)
    calls = []
    mock_http(monkeypatch, lambda req: (calls.append(req) or httpx.Response(200, json=response((.5,)))))

    def attempt(_):
        try:
            assert reranking.rank("q", ["x"]) == [(0, .5)]
            return True
        except reranking.RerankError as error:
            assert error.code == "rerank_budget_exceeded"
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(16))) == 3
    assert len(calls) == 3
    assert ledger_rows() == [("2026-01-01", 3, 390_000_000)]
    monkeypatch.setattr(reranking, "_today", lambda: "2026-01-02")
    assert attempt(None)
    assert ledger_rows()[-1] == ("2026-01-02", 1, 130_000_000)


def test_ledger_failure_stays_offline(monkeypatch, tmp_path):
    invalid = tmp_path / "not-sqlite.db"
    invalid.write_bytes(b"not a SQLite database")
    monkeypatch.setattr(config, "RERANK_BUDGET_DB_PATH", str(invalid))
    with pytest.raises(reranking.RerankError, match="rerank_budget_unavailable"):
        reranking.rank("q", ["a"])


@pytest.mark.parametrize("path", [":memory:", "file:memory?mode=memory&cache=shared", ""])
def test_budget_must_be_a_persistent_file(monkeypatch, path):
    monkeypatch.setattr(config, "RERANK_BUDGET_DB_PATH", path)
    with pytest.raises(reranking.RerankError, match="rerank_budget_path_invalid"):
        reranking.rank("q", ["a"])
