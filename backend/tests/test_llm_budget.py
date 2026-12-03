"""Persistent chat budgets, isolated SQLite and HTTP transport only; no .env."""
import importlib
import json
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import httpx
import pytest

from app import config, llm, llm_budget


PAYLOAD = {"model": "test-model", "messages": [{"role": "user", "content": "вопрос 🐈"}], "max_tokens": 30}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for name in (*llm_budget._PROTECTED_PATHS, "LLM_BUDGET_DB_PATH"):
        monkeypatch.setattr(config, name, str(tmp_path / (name + ".db")), raising=False)
    monkeypatch.setattr(config, "LLM_CONFIGURED", True)
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://llm.invalid")
    monkeypatch.setattr(config, "LLM_API_KEY", "fake-key")
    monkeypatch.setattr(config, "LLM_MODEL", "test-model")
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 10.0)
    monkeypatch.setattr(config, "LLM_RUB_PER_1K_TOKENS", 1.0)
    monkeypatch.setattr(config, "LLM_MAX_TOKENS", 30)
    monkeypatch.setattr(llm.time, "sleep", lambda *_: None)
    yield


def daily():
    with sqlite3.connect(config.LLM_BUDGET_DB_PATH) as cx:
        return cx.execute("SELECT day_utc,attempts,charged_nanorub,actual_tokens FROM llm_budget_daily "
                          "ORDER BY day_utc").fetchall()


def mock_http(monkeypatch, handler):
    client_type = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(llm.httpx, "Client", lambda **kw: client_type(transport=transport, **kw))


def response(usage=None):
    return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": usage}


def test_byte_upper_bound_covers_tools_history_and_output():
    payload = {**PAYLOAD, "tools": [{"function": {"description": "кириллица 🐈" * 100}}]}
    encoded = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert llm_budget.estimate_tokens(payload) == encoded + 30 + 64 * 3
    assert llm_budget.estimate_tokens(payload) > llm_budget.estimate_tokens(PAYLOAD)


def test_reservation_survives_reload_and_prevents_overshoot(monkeypatch):
    tokens = llm_budget.estimate_tokens(PAYLOAD)
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", tokens / 1000)
    llm_budget.reserve(PAYLOAD)
    # A new module instance has no in-memory counters to reset.
    importlib.reload(llm_budget)
    with pytest.raises(llm_budget.LLMBudgetExceeded):
        llm_budget.reserve(PAYLOAD)
    assert daily()[0][1:] == (1, tokens * 1_000_000, 0)


def test_utc_rollover_and_late_settlement_use_original_day_and_rate(monkeypatch):
    monkeypatch.setattr(llm_budget, "_today", lambda: "2026-12-03")
    first = llm_budget.reserve(PAYLOAD)
    monkeypatch.setattr(llm_budget, "_today", lambda: "2026-12-04")
    monkeypatch.setattr(config, "LLM_RUB_PER_1K_TOKENS", 2.0)
    second = llm_budget.reserve(PAYLOAD)
    llm_budget.settle(first, response({"prompt_tokens": 20, "completion_tokens": 10}))
    llm_budget.settle(second, response({"prompt_tokens": 30, "completion_tokens": 10}))
    assert daily() == [("2026-12-03", 1, 30_000_000, 30), ("2026-12-04", 1, 80_000_000, 40)]


def test_clock_is_utc(monkeypatch):
    seen = []
    original = llm_budget.datetime.datetime

    class Clock(original):
        @classmethod
        def now(cls, tz=None):
            seen.append(tz)
            return cls(2026, 12, 3, 23, 59, tzinfo=tz)

    monkeypatch.setattr(llm_budget.datetime, "datetime", Clock)
    assert llm_budget._today() == "2026-12-03"
    assert seen == [llm_budget.datetime.timezone.utc]


def test_usage_settlement_is_idempotent_and_does_not_double_cached_tokens():
    item = llm_budget.reserve(PAYLOAD)
    body = response({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                     "prompt_tokens_details": {"cached_tokens": 75},
                     "completion_tokens_details": {"reasoning_tokens": 10}})
    llm_budget.settle(item, body)
    llm_budget.settle(item, body)
    assert daily()[0][1:] == (1, 120_000_000, 120)
    assert body["usage"]["prompt_tokens_details"]["cached_tokens"] == 75


@pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": 1},
    {"prompt_tokens": -1, "completion_tokens": 1}, {"prompt_tokens": True, "completion_tokens": 2},
    {"prompt_tokens": "10", "completion_tokens": 2}, {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": None}])
def test_incomplete_or_invalid_usage_keeps_reservation(usage):
    item = llm_budget.reserve(PAYLOAD)
    before = daily()
    llm_budget.settle(item, response(usage))
    assert daily() == before


def test_actual_usage_above_reservation_is_recorded_and_blocks_followup(monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 1.0)
    item = llm_budget.reserve(PAYLOAD)
    llm_budget.settle(item, response({"prompt_tokens": 2000, "completion_tokens": 1}))
    assert daily()[0][1:] == (1, 2_001_000_000, 2001)
    with pytest.raises(llm_budget.LLMBudgetExceeded):
        llm_budget.reserve(PAYLOAD)


def test_tiny_tariff_rounds_reservations_up(monkeypatch):
    monkeypatch.setattr(config, "LLM_RUB_PER_1K_TOKENS", 1e-12)
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 1e-9)
    llm_budget.reserve(PAYLOAD)
    with pytest.raises(llm_budget.LLMBudgetExceeded):
        llm_budget.reserve(PAYLOAD)
    assert daily()[0][2] == 1


@pytest.mark.parametrize("budget,rate", [(float("nan"), 1), (float("inf"), 1), (-1, 1),
    (10, 0), (10, -1), (10, float("nan")), (10, float("inf"))])
def test_invalid_config_fails_closed_without_creating_file(monkeypatch, budget, rate):
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", budget)
    monkeypatch.setattr(config, "LLM_RUB_PER_1K_TOKENS", rate)
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_invalid"):
        llm_budget.reserve(PAYLOAD)
    assert not Path(config.LLM_BUDGET_DB_PATH).exists()


@pytest.mark.parametrize("name", llm_budget._PROTECTED_PATHS)
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_never_writes_protected_paths_or_sidecars(monkeypatch, name, suffix):
    target = Path(getattr(config, name))
    target.write_bytes(b"protected")
    monkeypatch.setattr(config, "LLM_BUDGET_DB_PATH", str(target) + suffix)
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_path_invalid"):
        llm_budget.reserve(PAYLOAD)
    assert target.read_bytes() == b"protected"


def test_rejects_own_sidecar_colliding_with_protected_file(monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", config.LLM_BUDGET_DB_PATH + "-wal")
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_path_invalid"):
        llm_budget.reserve(PAYLOAD)


@pytest.mark.parametrize("link_type", ["hard", "symbolic"])
def test_rejects_link_aliases(monkeypatch, tmp_path, link_type):
    protected = Path(config.DB_PATH)
    protected.write_bytes(b"protected")
    alias = tmp_path / "alias.db"
    try:
        if link_type == "hard":
            os.link(protected, alias)
        else:
            alias.symlink_to(protected)
    except OSError as exc:
        pytest.skip(f"OS cannot create {link_type} link: {type(exc).__name__}")
    monkeypatch.setattr(config, "LLM_BUDGET_DB_PATH", str(alias))
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_path_invalid"):
        llm_budget.reserve(PAYLOAD)
    assert protected.read_bytes() == b"protected"


@pytest.mark.parametrize("path", ["", ":memory:", "file:memory?mode=memory", "file:ledger.db"])
def test_requires_persistent_path(monkeypatch, path):
    monkeypatch.setattr(config, "LLM_BUDGET_DB_PATH", path)
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_path_invalid"):
        llm_budget.reserve(PAYLOAD)


def _process_reserve(args):
    path, budget = args
    config.LLM_BUDGET_DB_PATH = path
    config.LLM_DAILY_BUDGET_RUB = budget
    config.LLM_RUB_PER_1K_TOKENS = 1.0
    try:
        llm_budget.reserve(PAYLOAD)
        return True
    except llm_budget.LLMBudgetExceeded:
        return False


@pytest.mark.parametrize("executor", [ThreadPoolExecutor, ProcessPoolExecutor])
def test_atomic_reservations_across_workers(monkeypatch, executor):
    tokens = llm_budget.estimate_tokens(PAYLOAD)
    cap = tokens * 5 / 1000
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", cap)
    with executor(max_workers=4) as pool:
        accepted = list(pool.map(_process_reserve, [(config.LLM_BUDGET_DB_PATH, cap)] * 16))
    assert sum(accepted) == 5
    assert daily()[0][1:] == (5, tokens * 5_000_000, 0)


def test_locked_ledger_prevents_transport(monkeypatch):
    llm_budget.reserve(PAYLOAD)
    with sqlite3.connect(config.LLM_BUDGET_DB_PATH) as cx:
        cx.execute("BEGIN IMMEDIATE")
        mock_http(monkeypatch, lambda *_: pytest.fail("locked ledger must prevent paid HTTP"))
        with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_unavailable"):
            llm.chat_completion(PAYLOAD["messages"])


def test_corrupt_ledger_prevents_transport(monkeypatch):
    Path(config.LLM_BUDGET_DB_PATH).write_bytes(b"not SQLite")
    mock_http(monkeypatch, lambda *_: pytest.fail("corrupt ledger must prevent paid HTTP"))
    with pytest.raises(llm_budget.LLMBudgetError, match="llm_budget_unavailable"):
        llm.chat_completion(PAYLOAD["messages"])


def test_each_retry_reserves_before_http_and_keeps_unknown_failures(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        assert daily()[0][1] == len(calls)
        if len(calls) == 1:
            raise httpx.ReadTimeout("unknown outcome", request=request)
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json=response({"prompt_tokens": 100, "completion_tokens": 20}))

    mock_http(monkeypatch, handle)
    result = llm.chat_completion(PAYLOAD["messages"])
    assert result["usage"] == {"prompt_tokens": 100, "completion_tokens": 20}
    assert daily()[0][1] == 3 and daily()[0][3] == 120
    with sqlite3.connect(config.LLM_BUDGET_DB_PATH) as cx:
        rows = cx.execute("SELECT reserved_nanorub,charged_nanorub,actual_tokens FROM llm_budget_reservations").fetchall()
    assert rows[0][0] == rows[0][1] and rows[0][2] is None
    assert rows[1][0] == rows[1][1] and rows[1][2] is None
    assert rows[2][1:] == (120_000_000, 120)


def test_retry_denied_when_only_one_attempt_fits(monkeypatch):
    calls = []

    def handle(request):
        calls.append(True)
        # A separate worker has tightened the budget; a retry must recheck it.
        monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", daily()[0][2] / 1e9)
        return httpx.Response(503)

    mock_http(monkeypatch, handle)
    with pytest.raises(llm_budget.LLMBudgetExceeded):
        llm.chat_completion(PAYLOAD["messages"])
    assert calls == [True] and daily()[0][1] == 1


@pytest.mark.parametrize("status,body", [(401, b"secret body"), (200, b"invalid json"),
                                         (200, b'{"usage":null,"choices":[]}')])
def test_unknown_or_invalid_responses_keep_full_reserve(monkeypatch, status, body):
    mock_http(monkeypatch, lambda *_: httpx.Response(status, content=body))
    if status != 200 or body == b"invalid json":
        with pytest.raises(llm.LLMError):
            llm.chat_completion(PAYLOAD["messages"])
    else:
        llm.chat_completion(PAYLOAD["messages"])
    assert daily()[0][1] == 1 and daily()[0][3] == 0
    with sqlite3.connect(config.LLM_BUDGET_DB_PATH) as cx:
        reserved, charged = cx.execute("SELECT reserved_nanorub,charged_nanorub FROM llm_budget_reservations").fetchone()
    assert charged == reserved > 0


def test_transport_preserves_usage_and_counts_cache_once(monkeypatch):
    body = response({"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
                     "prompt_tokens_details": {"cached_tokens": 70}})
    mock_http(monkeypatch, lambda *_: httpx.Response(200, json=body))
    assert llm.chat_completion(PAYLOAD["messages"]) == body
    assert daily()[0][1:] == (1, 110_000_000, 110)


def test_payload_snapshot_matches_reservation_when_caller_mutates_input(monkeypatch):
    messages = [{"role": "user", "content": "small"}]
    tools = [{"type": "function", "function": {"name": "search", "description": "small"}}]
    original_reserve = llm_budget.reserve
    estimates = []

    def reserve(payload):
        item = original_reserve(payload)
        estimates.append(llm_budget.estimate_tokens(payload))
        messages[0]["content"] = "large" * 10000
        tools[0]["function"]["description"] = "large" * 10000
        return item

    def handle(request):
        payload = json.loads(request.content)
        assert payload["messages"][0]["content"] == "small"
        assert payload["tools"][0]["function"]["description"] == "small"
        assert llm_budget.estimate_tokens(payload) == estimates[0]
        return httpx.Response(200, json=response())

    monkeypatch.setattr(llm_budget, "reserve", reserve)
    mock_http(monkeypatch, handle)
    llm.chat_completion(messages, tools)
