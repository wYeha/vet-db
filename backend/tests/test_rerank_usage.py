"""Synthetic offline usage tests; all databases live under pytest tmp_path."""
import os
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
import json
import sqlite3
import uuid

import httpx
import pytest

from app import config, reranking
from test_reranking import rerank_config, mock_http, response, ledger_rows


def rows():
    with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
        cx.row_factory = sqlite3.Row
        return [dict(row) for row in cx.execute("SELECT * FROM rerank_usage_attempts")]


@pytest.mark.parametrize("usage,expected", [
    (None, None), ({}, None), ({"total_tokens": None}, None),
    ({"total_tokens": True}, None), ({"total_tokens": False}, None),
    ({"total_tokens": 1.0}, None), ({"total_tokens": "12"}, None),
    ({"total_tokens": -1}, None), ([], None),
    ({"total_tokens": 0}, 0), ({"total_tokens": 17}, 17),
    ({"total_tokens": 2**80}, 2**80),
])
def test_usage_types(monkeypatch, usage, expected):
    body = response((.5,))
    if usage is not None:
        body["usage"] = usage
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=body))
    assert reranking.rank("private query", ["private document"]) == [(0, .5)]
    snapshot = reranking.last_usage()
    assert snapshot["reported_total_tokens"] == expected
    assert snapshot["outcome"] == "success"
    assert snapshot["documents"] == 1 and snapshot["document_chars"] == 16
    assert str(uuid.UUID(snapshot["attempt_id"])) == snapshot["attempt_id"]
    stored = rows()[0]
    assert stored.pop("day_utc") == reranking._today()
    if expected is not None and expected > 2**63 - 1:
        assert stored["reported_total_tokens"] == str(expected)
        stored["reported_total_tokens"] = int(stored["reported_total_tokens"])
    assert stored == snapshot
    assert ledger_rows()[0][2] == snapshot["reserved_tokens"] * 1_000_000
    snapshot["outcome"] = "mutated"
    assert reranking.last_usage()["outcome"] == "success"


@pytest.mark.parametrize("status,body,code", [
    (200, {"results": [], "usage": {"total_tokens": 19}}, "rerank_response_invalid"),
    (429, {"usage": {"total_tokens": 20}}, "rerank_provider_rate_limit"),
    (500, {"usage": {"total_tokens": 21}}, "rerank_provider_error"),
    (401, {"usage": {"total_tokens": 0}}, "rerank_provider_error"),
])
def test_errors_keep_known_usage(monkeypatch, status, body, code):
    mock_http(monkeypatch, lambda _: httpx.Response(status, json=body))
    with pytest.raises(reranking.RerankError, match=code):
        reranking.rank("q", ["doc"])
    assert rows()[0]["outcome"] == code
    assert rows()[0]["reported_total_tokens"] == body["usage"]["total_tokens"]


@pytest.mark.parametrize("content", [b"secret invalid json", b'{"usage":{"total_tokens":1,"total_tokens":2}}',
                                      b'{"usage":{"total_tokens":NaN}}'])
def test_unparseable_usage_unknown(monkeypatch, content):
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=content))
    with pytest.raises(reranking.RerankError, match="rerank_response_invalid"):
        reranking.rank("q", ["doc"])
    assert rows()[0]["reported_total_tokens"] is None


def test_timeout_sanitized_and_private(monkeypatch, caplog):
    secret = "credential-query-document-sensitive"
    def handle(req):
        raise httpx.ReadTimeout(secret, request=req)
    mock_http(monkeypatch, handle)
    with pytest.raises(reranking.RerankError) as error:
        reranking.rank(secret, [secret])
    assert str(error.value) == "rerank_network_error"
    assert rows()[0]["reported_total_tokens"] is None
    assert rows()[0]["outcome"] == "rerank_network_error"
    with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
        dump = "\n".join(cx.iterdump())
    assert secret not in dump and "test-secret" not in dump
    assert secret not in caplog.text and "test-secret" not in caplog.text


def test_legacy_ledger_preserved_and_atomic_visible(monkeypatch):
    with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
        cx.execute("CREATE TABLE rerank_budget_daily (day_utc TEXT PRIMARY KEY, attempts INTEGER NOT NULL, reserved_nanorub INTEGER NOT NULL)")
        cx.execute("INSERT INTO rerank_budget_daily VALUES (?,2,1000)", (reranking._today(),))
    def handle(_):
        assert ledger_rows()[0][1] == 3
        assert rows()[0]["outcome"] == "reserved"
        return httpx.Response(200, json=response((.5,)))
    mock_http(monkeypatch, handle)
    reranking.rank("q", ["a"])
    assert ledger_rows()[0][1:] == (3, 130_001_000)


def test_schema_failure_rolls_back_reservation():
    with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
        cx.execute("CREATE TABLE rerank_budget_daily (day_utc TEXT PRIMARY KEY, attempts INTEGER NOT NULL, reserved_nanorub INTEGER NOT NULL)")
        cx.execute("INSERT INTO rerank_budget_daily VALUES (?,2,1000)", (reranking._today(),))
        cx.execute("CREATE TABLE rerank_usage_attempts (incompatible TEXT)")
    with pytest.raises(reranking.RerankError, match="rerank_budget_unavailable"):
        reranking.rank("q", ["a"])
    assert ledger_rows()[0][1:] == (2, 1000)
    assert reranking.last_usage() is None


def test_budget_denial_has_no_new_attempt_and_outcome_is_constrained(monkeypatch):
    monkeypatch.setattr(config, "RERANK_DAILY_REQUEST_LIMIT", 1)
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=response((.5,))))
    reranking.rank("q", ["a"])
    with pytest.raises(reranking.RerankError, match="rerank_budget_exceeded"):
        reranking.rank("q", ["a"])
    assert reranking.last_usage() is None
    assert len(rows()) == ledger_rows()[0][1] == 1
    with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
        with pytest.raises(sqlite3.IntegrityError):
            cx.execute("UPDATE rerank_usage_attempts SET outcome=?", ("sensitive provider message",))
    assert rows()[0]["outcome"] == "success"


def test_finish_failure_keeps_result_and_reserve(monkeypatch):
    def handle(_):
        with sqlite3.connect(config.RERANK_BUDGET_DB_PATH) as cx:
            cx.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON rerank_usage_attempts BEGIN SELECT RAISE(FAIL, 'secret'); END")
        return httpx.Response(200, json={**response((.5,)), "usage": {"total_tokens": 8}})
    mock_http(monkeypatch, handle)
    assert reranking.rank("q", ["a"]) == [(0, .5)]
    assert reranking.last_usage()["reported_total_tokens"] == 8
    assert rows()[0]["outcome"] == "reserved"
    assert ledger_rows()[0][1:] == (1, 130_000_000)


def test_reset_empty_invalid_disabled_and_mock_reserve(monkeypatch):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=response((.5,))))
    reranking.rank("q", ["a"])
    assert reranking.last_usage() is not None
    reranking.reset_usage()
    assert reranking.last_usage() is None
    reranking.rank("q", ["a"])
    assert reranking.rank("q", []) == []
    assert reranking.last_usage() is None
    reranking.rank("q", ["a"])
    with pytest.raises(reranking.RerankError):
        reranking.rank("", ["a"])
    assert reranking.last_usage() is None
    # Existing two-argument test stubs returning None remain supported.
    monkeypatch.setattr(reranking, "_reserve", lambda settings, tokens: None)
    assert reranking.rank("q", ["a"]) == [(0, .5)]
    assert reranking.last_usage() is None
    monkeypatch.setattr(config, "RERANK_ENABLED", False)
    with pytest.raises(reranking.RerankError):
        reranking.rank("q", ["a"])
    assert reranking.last_usage() is None


def test_thread_and_context_isolation(monkeypatch):
    mock_http(monkeypatch, lambda req: httpx.Response(200, json={
        **response((.5,)), "usage": {"total_tokens": len(json.loads(req.content)["documents"][0])}}))
    reranking.reset_usage()
    def run(i):
        reranking.rank("q", ["a" * i])
        snapshot = reranking.last_usage()
        assert snapshot["reported_total_tokens"] == i
        assert snapshot["document_chars"] == i
        return snapshot["attempt_id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(run, range(1, 17)))
    assert len(set(ids)) == 16
    assert reranking.last_usage() is None
    assert len(rows()) == ledger_rows()[0][1] == 16
    # Interleave independent contexts without an event loop's local sockets.
    first, second = Context(), Context()
    first_id, second_id = first.run(run, 20), second.run(run, 21)
    assert first.run(reranking.last_usage)["attempt_id"] == first_id
    assert second.run(reranking.last_usage)["attempt_id"] == second_id
    first.run(reranking.reset_usage)
    assert first.run(reranking.last_usage) is None
    assert second.run(reranking.last_usage)["attempt_id"] == second_id
    assert reranking.last_usage() is None
    assert Context().run(reranking.last_usage) is None
