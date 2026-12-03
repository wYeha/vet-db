"""Юнит-тесты чат-эндпоинта на МОКЕ LLM (без реального router.ai).

Покрывают: happy-path (модель зовёт search → hits собраны), нет ключа → 503,
лимит петли function-calling, превышение суточного бюджета → 429.
"""
import json
import os
import sqlite3
from contextlib import nullcontext

os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, db as index_db, history, llm_budget
from app.main import app
from app.routers import chat as chat_mod
from app.schemas import ChatRequest, SearchHit

client = TestClient(app)

# оригинал до подмены в фикстуре — нужен тесту, который проверяет реальный парсинг
_ORIG_RUN_SEARCH = chat_mod._run_search


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LLM_BUDGET_DB_PATH", str(tmp_path / "llm_budget.db"))
    monkeypatch.setattr(config, "HISTORY_DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(config, "VECTOR_DB_PATH", str(tmp_path / "vectors.db"))
    monkeypatch.setattr(config, "EMBEDDING_BUDGET_DB_PATH", str(tmp_path / "embedding.db"))
    monkeypatch.setattr(config, "RERANK_BUDGET_DB_PATH", str(tmp_path / "rerank.db"))
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)
    monkeypatch.setattr(config, "RERANK_ENABLED", False)
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://llm.invalid")
    monkeypatch.setattr(config, "LLM_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_MODEL", "test-model")
    monkeypatch.setattr(config, "LLM_MAX_TOKENS", 700)
    # A tiny empty corpus exercises SQL paths without reading a production DB.
    path = str(tmp_path / "index.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(index_db, "DB_PATH", path)
    with sqlite3.connect(path) as cx:
        cx.executescript("""
            CREATE TABLE sources(id INTEGER PRIMARY KEY, title TEXT, description TEXT, num_pages INTEGER);
            CREATE VIRTUAL TABLE pages_fts USING fts5(markdown,source_id UNINDEXED,source_title UNINDEXED,page_index UNINDEXED);
            CREATE VIRTUAL TABLE diseases_fts USING fts5(name,body,disease_id UNINDEXED);
            CREATE VIRTUAL TABLE ontology_fts USING fts5(chapter_title,summary,source_id UNINDEXED,
                source_slug UNINDEXED,source_title UNINDEXED,page_index UNINDEXED,kind UNINDEXED);
        """)
    monkeypatch.setattr(history, "HISTORY_DB_PATH", str(tmp_path / "history.db"))
    history.init_schema()
    # включаем «сконфигурированный» ассистент и безопасные лимиты по умолчанию
    monkeypatch.setattr(config, "LLM_CONFIGURED", True)
    monkeypatch.setattr(config, "LLM_MAX_TOOL_CALLS", 3)
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "tools")
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 100.0)
    monkeypatch.setattr(config, "LLM_RUB_PER_1K_TOKENS", 0.2)
    # детерминированный поиск, не зависящий от содержимого БД
    monkeypatch.setattr(
        chat_mod, "_run_search",
        lambda *a, **k: [
            SearchHit(type="page", source_id=1, source_title="Книга",
                      page_index=4, snippet="<mark>текст</mark>", score=-1.0)
        ],
    )
    yield


def _transport(monkeypatch, reply):
    """Keep the real transport/budget; substitute only the HTTP boundary."""
    client_type = httpx.Client

    def handle(request):
        return httpx.Response(200, json=reply(json.loads(request.content)))

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(chat_mod.llm.httpx, "Client",
                        lambda **kw: client_type(transport=transport, **kw))
    monkeypatch.setattr(chat_mod.llm, "_MAX_RETRIES", 0)


def _budget_totals():
    with sqlite3.connect(config.LLM_BUDGET_DB_PATH) as cx:
        return cx.execute("SELECT attempts,actual_tokens,charged_nanorub FROM llm_budget_daily").fetchone()


@pytest.fixture
def _direct_chat(monkeypatch):
    """Exercise the router without TestClient, production DBs, or HTTP."""
    monkeypatch.setattr(chat_mod, "connection", lambda: nullcontext(None))
    monkeypatch.setattr(chat_mod, "_lookup_ontology", lambda *a: [])
    monkeypatch.setattr(chat_mod, "_persist_history", lambda *a: 0)
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)


@pytest.mark.parametrize("mode", ["ontology", "hybrid"])
def test_regression_keyword_usage_survives_retrieval_error(monkeypatch, _direct_chat, mode):
    calls = []

    def keywords(*a, **k):
        calls.append(True)
        return _final_msg("термин")

    def fail_retrieval(*a):
        raise RuntimeError("retrieval failed")

    _transport(monkeypatch, keywords)
    monkeypatch.setattr(chat_mod, "_lookup_ontology", fail_retrieval)
    with pytest.raises(RuntimeError, match="retrieval failed"):
        chat_mod.chat(ChatRequest(message="вопрос", mode=mode))
    assert calls == [True]
    assert _budget_totals() == (1, 135, 27_000_000)


@pytest.mark.parametrize("tool_mode,successful_calls", [("inline", 1), ("tools", 1), ("tools", 2)])
def test_regression_paid_usage_survives_later_llm_error(
    monkeypatch, _direct_chat, tool_mode, successful_calls,
):
    monkeypatch.setattr(config, "LLM_TOOL_MODE", tool_mode)
    calls = []

    def llm_reply(*a, **k):
        calls.append(True)
        if len(calls) > successful_calls:
            raise chat_mod.llm.LLMError("secret provider failure")
        return _final_msg("термин") if tool_mode == "inline" else _tool_call_msg()

    _transport(monkeypatch, llm_reply)
    with pytest.raises(chat_mod.HTTPException) as exc:
        chat_mod.chat(ChatRequest(message="вопрос", mode=None))
    assert exc.value.status_code == 502
    assert "secret" not in exc.value.detail
    assert len(calls) == successful_calls + 1
    attempts, actual, charged = _budget_totals()
    assert attempts == successful_calls + 1
    assert actual == successful_calls * (135 if tool_mode == "inline" else 120)
    assert charged > actual * 200_000  # Failed attempt retains its reservation.


@pytest.mark.parametrize("tool_mode", ["inline", "tools"])
def test_regression_budget_blocks_next_paid_call(monkeypatch, _direct_chat, tool_mode):
    monkeypatch.setattr(config, "LLM_TOOL_MODE", tool_mode)
    # Reserve one whole attempt; after the paid reply, leave insufficient room
    # for the next one (even though the actual reported usage was much smaller).
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 10.0)
    calls = []

    def first_reply(*a, **k):
        calls.append(True)
        monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", .04)
        return _final_msg("термин") if tool_mode == "inline" else _tool_call_msg()

    _transport(monkeypatch, first_reply)
    for _ in range(2):
        with pytest.raises(chat_mod.HTTPException) as exc:
            chat_mod.chat(ChatRequest(message="вопрос", mode=None))
        assert exc.value.status_code == 429
    assert calls == [True]
    assert _budget_totals()[:2] == (1, 135 if tool_mode == "inline" else 120)


@pytest.mark.parametrize("tool_mode", ["inline", "tools"])
def test_regression_success_accounts_once(monkeypatch, _direct_chat, tool_mode):
    monkeypatch.setattr(config, "LLM_TOOL_MODE", tool_mode)
    responses = iter([
        _final_msg("термин") if tool_mode == "inline" else _tool_call_msg(),
        _final_msg("ответ"),
    ])
    _transport(monkeypatch, lambda *a: next(responses))
    result = chat_mod.chat(ChatRequest(message="вопрос", mode=None))
    expected = 270 if tool_mode == "inline" else 255
    assert result.answer == "ответ" and len(result.hits) == 1
    assert result.usage.tokens_prompt + result.usage.tokens_completion == expected
    assert _budget_totals() == (2, expected, expected * 200_000)


def test_regression_removed_pharma_scope_is_empty(monkeypatch):
    def forbidden(*a, **k):
        pytest.fail("removed scope must not broaden to books/diseases")

    monkeypatch.setattr(chat_mod, "_search_books", forbidden)
    monkeypatch.setattr(chat_mod, "_search_diseases", forbidden)
    assert "pharma" not in chat_mod._SEARCH_TOOL["function"]["parameters"]["properties"]["scope"]["enum"]
    assert _ORIG_RUN_SEARCH(None, "термин", scope="pharma") == []
    assert _ORIG_RUN_SEARCH(None, "термин", scope="pharma", or_mode=True) == []


@pytest.mark.parametrize("mode,flag", [("hybrid", False), ("ontology", True)])
@pytest.mark.parametrize("warning", [
    "embedding_network_error", "embedding_provider_rate_limit", "embedding_budget_exceeded",
])
def test_regression_fallback_keeps_response_contract_and_persists_notice(
    monkeypatch, _direct_chat, mode, flag, warning,
):
    from app import vector_refinement

    baseline = [SearchHit(type="page", source_id=1, page_index=4, origin="fulltext")]
    persisted = []
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", flag)
    monkeypatch.setattr(chat_mod.llm, "chat_completion", lambda *a, **k: _final_msg("термин"))
    monkeypatch.setattr(chat_mod, "refine_ontology_hits", lambda *a: [])
    monkeypatch.setattr(chat_mod, "fulltext_fallback_hits", lambda *a, **k: baseline)
    monkeypatch.setattr(vector_refinement, "refine", lambda *a, **k: (baseline, [warning]))
    monkeypatch.setattr(chat_mod, "_persist_history", lambda *a: (persisted.append(a) or 42))
    result = chat_mod.chat(ChatRequest(message="вопрос", mode=mode))
    assert result.answer == "" and result.hits == baseline
    assert result.retrieval_warnings == [warning] and result.conversation_id == 42
    assert result.usage.tokens_prompt == 120 and result.usage.tokens_completion == 15
    assert result.usage.tool_calls == 1
    assert persisted[0][1] == "" and persisted[0][4] == [warning]


def _tool_call_msg(q="ампициллин"):
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search",
                                 "arguments": json.dumps({"q": q})},
                }],
            }
        }],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def _final_msg(text="Нашёл источник, см. ниже."):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 15},
    }


def test_no_key_returns_503(monkeypatch):
    monkeypatch.setattr(config, "LLM_CONFIGURED", False)
    r = client.post("/api/chat", json={"message": "чем лечить?"})
    assert r.status_code == 503
    assert "сконфигур" in r.json()["detail"].lower()


def test_happy_path_tool_then_answer(monkeypatch):
    responses = [_tool_call_msg(), _final_msg("Нашёл: Книга, стр. 5.")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)

    # mode=None → ретрив по контентному FTS (старый tools-путь), не онтология
    r = client.post("/api/chat", json={"message": "антибиотик для собаки", "mode": None})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == "Нашёл: Книга, стр. 5."
    assert len(body["hits"]) == 1
    assert body["hits"][0]["type"] == "page"
    assert body["usage"]["tool_calls"] == 1
    assert body["usage"]["tokens_prompt"] == 220  # 100 + 120
    assert calls["n"] == 2


def test_loop_limit_forces_finalization(monkeypatch):
    monkeypatch.setattr(config, "LLM_MAX_TOOL_CALLS", 2)
    calls = {"n": 0}

    def always_tool(messages, tools=None, tool_choice=None):
        calls["n"] += 1
        # модель упорно зовёт tool; на финальном шаге tools=None → берём content
        msg = _tool_call_msg()
        msg["choices"][0]["message"]["content"] = "Финальный ответ."
        return msg

    monkeypatch.setattr(chat_mod.llm, "chat_completion", always_tool)

    r = client.post("/api/chat", json={"message": "зациклись", "mode": None})
    assert r.status_code == 200
    # max_iters=2 → 2 итерации с tool + 1 финальная = 3 вызова модели
    assert calls["n"] == 3
    assert r.json()["usage"]["tool_calls"] == 2


def test_budget_exceeded_returns_429(monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 0.0)

    def fake(messages, tools=None, tool_choice=None):
        return _final_msg()

    _transport(monkeypatch, lambda *_: pytest.fail("exhausted budget must prevent HTTP"))

    r = client.post("/api/chat", json={"message": "привет"})
    assert r.status_code == 429
    assert "бюджет" in r.json()["detail"].lower()


def test_llm_error_returns_502(monkeypatch):
    def boom(messages, tools=None, tool_choice=None):
        raise chat_mod.llm.LLMError("network down")

    monkeypatch.setattr(chat_mod.llm, "chat_completion", boom)

    r = client.post("/api/chat", json={"message": "привет"})
    assert r.status_code == 502
    # наружу не утекают внутренние детали ошибки провайдера
    assert "network" not in r.json()["detail"].lower()


def test_bad_tool_args_do_not_crash(monkeypatch):
    # модель присылает нечисловые limit/source_id — не должно быть 500
    responses = [
        {
            "choices": [{
                "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "search", "arguments": json.dumps(
                            {"q": "тест", "limit": "abc", "source_id": "xx"})},
                    }],
                }
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
        _final_msg("Готово."),
    ]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    # реальный _run_search (не мок), чтобы проверить защиту парсинга аргументов
    monkeypatch.setattr(chat_mod, "_run_search", _ORIG_RUN_SEARCH)
    r = client.post("/api/chat", json={"message": "поиск", "mode": None})
    assert r.status_code == 200
    assert r.json()["answer"] == "Готово."


def test_inline_extracts_keywords_then_searches(monkeypatch):
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "inline")
    # два LLM-вызова: 1) извлечение ключевых слов, 2) финальный ответ
    responses = [_final_msg("сальмонеллёз птица"), _final_msg("Смотрите источник ниже.")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    # записываем, с каким q реально идёт поиск
    seen = {}

    def rec_search(db, q, scope="all", source_id=None, limit=10, or_mode=False):
        seen["q"] = q
        seen["or_mode"] = or_mode
        return [SearchHit(type="page", source_id=1, source_title="Книга",
                          page_index=4, snippet="<mark>x</mark>", score=-1.0)]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "_run_search", rec_search)

    r = client.post(
        "/api/chat",
        json={"message": "Что почитать про сальмонеллёз у птицы?", "mode": None},
    )
    assert r.status_code == 200
    body = r.json()
    # поиск шёл по ИЗВЛЕЧЁННЫМ ключевым словам, а не по сырому вопросу
    assert seen["q"] == "сальмонеллёз птица"
    assert calls["n"] == 2  # извлечение + финал
    assert body["answer"] == "Смотрите источник ниже."
    assert len(body["hits"]) == 1
    assert body["usage"]["tool_calls"] == 1


def test_inline_or_fallback_when_and_empty(monkeypatch):
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "inline")
    responses = [_final_msg("сальмонеллёз птица корма"), _final_msg("Нашлось по OR.")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    modes = []

    def rec_search(db, q, scope="all", source_id=None, limit=10, or_mode=False):
        modes.append(or_mode)
        if not or_mode:
            return []  # точный AND — пусто
        return [SearchHit(type="page", source_id=2, source_title="Книга2",
                          page_index=1, snippet="<mark>y</mark>", score=-1.0)]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "_run_search", rec_search)

    r = client.post(
        "/api/chat",
        json={"message": "чем кормить при сальмонеллёзе птиц?", "mode": None},
    )
    assert r.status_code == 200
    body = r.json()
    # сначала AND (пусто), затем OR-фолбэк (нашлось)
    assert modes == [False, True]
    assert len(body["hits"]) == 1
    assert body["hits"][0]["source_id"] == 2


def test_inline_merges_or_when_and_thin(monkeypatch):
    # AND даёт мало (<3) строгих хитов → подмешиваем OR, AND-хиты первыми, дедуп
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "inline")
    responses = [_final_msg("стрептококкоз"), _final_msg("Нашлось, см. ниже.")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    and_page = SearchHit(type="page", source_id=1, source_title="AND-книга",
                         page_index=4, snippet="<mark>a</mark>", score=-2.0)
    modes = []

    def rec_search(db, q, scope="all", source_id=None, limit=10, or_mode=False):
        modes.append(or_mode)
        if not or_mode:
            return [and_page]  # один AND-хит (< порога 3)
        # OR-хиты: первый дублирует AND (page 1/4), остальные новые
        return [
            and_page,
            SearchHit(type="page", source_id=21, source_title="Диссертация",
                      page_index=2, snippet="<mark>b</mark>", score=-1.0),
            SearchHit(type="disease", ref_id=7, source_title=None,
                      title="Стрептококкоз", snippet="c", score=-0.5),
        ]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "_run_search", rec_search)

    r = client.post("/api/chat", json={"message": "стрептококкоз", "mode": None})
    assert r.status_code == 200
    body = r.json()
    # запускались оба режима: сначала AND, затем OR
    assert modes == [False, True]
    hits = body["hits"]
    # дедуп: AND-страница не повторяется → всего 3 уникальных хита
    assert len(hits) == 3
    # AND-хит первым
    assert hits[0]["source_id"] == 1
    # OR-добавки после и без дублей
    keys = [(h["type"], h.get("source_id"), h.get("page_index"), h.get("ref_id"))
            for h in hits]
    assert len(keys) == len(set(keys))
    assert hits[1]["source_id"] == 21
    assert hits[2]["type"] == "disease"


def test_inline_no_or_when_and_rich(monkeypatch):
    # AND даёт >=3 строгих хитов → OR НЕ вызывается вовсе
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "inline")
    responses = [_final_msg("ампициллин собака доза"), _final_msg("Готово.")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    modes = []

    def rec_search(db, q, scope="all", source_id=None, limit=10, or_mode=False):
        modes.append(or_mode)
        return [
            SearchHit(type="page", source_id=1, source_title="К1",
                      page_index=i, snippet="<mark>x</mark>", score=-1.0)
            for i in range(3)
        ]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "_run_search", rec_search)

    r = client.post("/api/chat", json={"message": "доза ампициллина собаке", "mode": None})
    assert r.status_code == 200
    body = r.json()
    # OR не запускался: только один (AND) вызов поиска
    assert modes == [False]
    assert len(body["hits"]) == 3


def test_vector_mode_returns_501_before_llm_and_budget(monkeypatch):
    # Вектор-режим: 501 ДО бюджет-гарда и любого вызова LLM (бюджет не тратим).
    # Бюджет обнулён — если бы гард сработал, был бы 429; ждём именно 501.
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 0.0)

    def boom(messages, tools=None, tool_choice=None):
        raise AssertionError("LLM не должен вызываться в вектор-режиме")

    monkeypatch.setattr(chat_mod.llm, "chat_completion", boom)

    r = client.post("/api/chat", json={"message": "что-нибудь", "mode": "vector"})
    assert r.status_code == 501
    assert "вектор" in r.json()["detail"].lower()


def test_explicit_hybrid_mode_uses_refinement_with_ontology_flag_off(monkeypatch):
    from app import vector_refinement

    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)
    monkeypatch.setattr(chat_mod, "_extract_keywords", lambda *_: "ключевые слова")
    monkeypatch.setattr(chat_mod, "_lookup_ontology", lambda *_: [])
    monkeypatch.setattr(chat_mod, "_persist_history", lambda *a, **k: 0)
    calls = []

    def refine(db, rows, keywords, message, baseline, **kwargs):
        assert kwargs.get("expand") is True
        calls.append((keywords, message))
        return baseline, ["embedding_network_error"]

    monkeypatch.setattr(vector_refinement, "refine", refine)
    request = {"message": "Контрольный запрос"}
    ordinary = client.post("/api/chat", json={**request, "mode": "ontology"})
    assert ordinary.status_code == 200
    assert calls == []
    hybrid = client.post("/api/chat", json={**request, "mode": "hybrid"})
    assert hybrid.status_code == 200
    assert calls == [("ключевые слова", request["message"])]
    assert hybrid.json()["answer"] == ""
    assert hybrid.json()["retrieval_warnings"] == ["embedding_network_error"]


def test_ontology_mode_uses_search_ontology_not_fts(monkeypatch):
    # Онтология-режим: ретрив ТОЛЬКО по search_ontology, контентный _run_search не зовём.
    # Модель зовётся ОДИН раз (только ключевые слова); выводов не пишет, ответ пустой.
    responses = [_final_msg("стрептококкоз свиньи")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    def boom_search(*a, **k):
        raise AssertionError("контентный FTS не должен вызываться в онтология-режиме")

    def fake_ontology(db, q, limit=20):
        return [
            {
                "source_id": 3, "source_slug": "book3", "source_title": "К1",
                "chapter_title": "Стрептококкозы", "page_index": 12, "kind": "chapter",
                "snippet": "<mark>стрептококкоз</mark>", "score": -1.0,
            },
            {
                "source_id": 3, "source_slug": "book3", "source_title": "К1",
                "chapter_title": None, "page_index": None, "kind": "book",
                "snippet": "<mark>о книге</mark>", "score": -0.5,
            },
        ]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "_run_search", boom_search)
    monkeypatch.setattr(chat_mod, "search_ontology", fake_ontology)
    # этап 2 не должен зависеть от реальной БД: в теле ничего не находится → фолбэк
    from app import ontology as ontology_mod
    monkeypatch.setattr(ontology_mod, "_best_page", lambda *a, **k: None)
    monkeypatch.setattr(ontology_mod, "_shift_fallback_start", lambda db, sid, page: page)

    r = client.post("/api/chat", json={"message": "стрептококкоз у свиней", "mode": "ontology"})
    assert r.status_code == 200
    body = r.json()
    # ровно 1 LLM-вызов (ключевые слова); ответа-вывода модель НЕ пишет
    assert calls["n"] == 1
    assert body["answer"] == ""
    # строки онтологии смаплены в SearchHit(type=page) — это и есть результат
    hits = body["hits"]
    assert len(hits) == 2
    assert hits[0]["type"] == "page"
    assert hits[0]["source_id"] == 3
    assert hits[0]["page_index"] == 12
    assert hits[0]["title"] == "Стрептококкозы"
    assert hits[0]["precise"] is False
    # уровень книги: page_index=None, пометка «о книге»
    assert hits[1]["page_index"] is None
    assert hits[1]["title"] == "о книге"
    assert hits[1]["precise"] is False


_ONT_ROWS = [
    {
        "source_id": 3, "source_slug": "book3", "source_title": "К1",
        "chapter_title": "Стрептококкозы", "page_index": 12, "kind": "chapter",
        "snippet": "<mark>аннотация</mark>", "score": -1.0,
    },
]


def test_ontology_mode_refine_operational_error_falls_back(monkeypatch):
    # старый index.db (нет pages_fts / page_end) → refine бросает OperationalError →
    # 200 и прежний маппинг строк онтологии
    import sqlite3 as _sqlite3

    monkeypatch.setattr(chat_mod.llm, "chat_completion",
                        lambda messages, tools=None, tool_choice=None: _final_msg("стрептококкоз"))
    monkeypatch.setattr(chat_mod, "search_ontology", lambda db, q, limit=20: list(_ONT_ROWS))

    def raise_op(db, rows, keywords):
        raise _sqlite3.OperationalError("no such table: pages_fts")

    monkeypatch.setattr(chat_mod, "refine_ontology_hits", raise_op)

    r = client.post("/api/chat", json={"message": "стрептококкоз", "mode": "ontology"})
    assert r.status_code == 200
    hits = r.json()["hits"]
    assert len(hits) == 1
    assert hits[0]["page_index"] == 12
    assert hits[0]["snippet"] == "<mark>аннотация</mark>"
    assert hits[0]["precise"] is False


def test_ontology_mode_refine_precise_hit(monkeypatch):
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        calls["n"] += 1
        return _final_msg("стрептококкоз Streptococcus suis")

    seen = {}

    def fake_refine(db, rows, keywords):
        seen["keywords"] = keywords
        seen["rows"] = rows
        return [SearchHit(type="page", source_id=3, source_title="К1", page_index=15,
                          title="Стрептококкозы", snippet="…<mark>suis</mark>…",
                          score=-1.0, precise=True)]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "search_ontology", lambda db, q, limit=20: list(_ONT_ROWS))
    monkeypatch.setattr(chat_mod, "refine_ontology_hits", fake_refine)

    r = client.post("/api/chat", json={"message": "стрептококкоз у свиней", "mode": "ontology"})
    assert r.status_code == 200
    body = r.json()
    assert calls["n"] == 1
    assert body["answer"] == ""
    assert seen["keywords"] == "стрептококкоз Streptococcus suis"
    assert seen["rows"] == _ONT_ROWS
    assert len(body["hits"]) == 1
    assert body["hits"][0]["page_index"] == 15
    assert body["hits"][0]["precise"] is True


def test_ontology_mode_survives_missing_ontology_fts(monkeypatch):
    # Старый index.db без ontology_fts → OperationalError не роняет режим (пустая карта).
    import sqlite3 as _sqlite3

    responses = [_final_msg("ключевые слова")]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    def raise_op(db, q, limit=20):
        raise _sqlite3.OperationalError("no such table: ontology_fts")

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "search_ontology", raise_op)
    # запасной путь не должен ходить в реальную БД
    monkeypatch.setattr(chat_mod, "fulltext_fallback_hits", lambda *a, **k: [])

    r = client.post("/api/chat", json={"message": "что-нибудь", "mode": "ontology"})
    assert r.status_code == 200
    body = r.json()
    # ровно 1 LLM-вызов (ключевые слова), карта пуста → нет хитов и нет ответа
    assert calls["n"] == 1
    assert body["hits"] == []
    assert body["answer"] == ""


# --- Пакет А: запасной путь и видовой буст ---------------------------------

def _ft_hit(sid, page, title="К"):
    return SearchHit(type="page", source_id=sid, source_title=title, page_index=page,
                     snippet="<mark>x</mark>", score=-1.0, origin="fulltext")


def _setup_ont(monkeypatch, rows, refined=None, fulltext=None, species=None):
    calls = {"llm": 0, "ft": 0}

    def fake(messages, tools=None, tool_choice=None):
        calls["llm"] += 1
        return _final_msg("тилозин tylosin")

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)
    monkeypatch.setattr(chat_mod, "search_ontology", lambda db, q, limit=20: list(rows))
    if refined is not None:
        monkeypatch.setattr(chat_mod, "refine_ontology_hits", lambda db, r, k: list(refined))

    def ft(db, kw, limit=8, species_key=None):
        calls["ft"] += 1
        hs = list(fulltext or [])
        if species_key is not None:
            hs = sorted(hs, key=species_key)
        return hs[:limit]

    monkeypatch.setattr(chat_mod, "fulltext_fallback_hits", ft)
    monkeypatch.setattr(chat_mod, "source_species", lambda db: dict(species or {}))
    return calls


def _precise(sid, page):
    return SearchHit(type="page", source_id=sid, source_title="К", page_index=page,
                     snippet="s", score=-1.0, precise=True)


def test_ontology_empty_uses_fulltext_fallback(monkeypatch):
    calls = _setup_ont(monkeypatch, [], fulltext=[_ft_hit(1, 5), _ft_hit(2, 7)])
    r = client.post("/api/chat", json={"message": "что-то", "mode": "ontology"})
    hits = r.json()["hits"]
    assert [h["origin"] for h in hits] == ["fulltext", "fulltext"]
    assert hits[0]["precise"] is None
    assert calls["ft"] == 1 and calls["llm"] == 1


def test_ontology_found_no_fulltext(monkeypatch):
    calls = _setup_ont(monkeypatch, _ONT_ROWS, refined=[_precise(3, 15)],
                       fulltext=[_ft_hit(1, 1)])
    r = client.post("/api/chat", json={"message": "x", "mode": "ontology"})
    hits = r.json()["hits"]
    assert [h["origin"] for h in hits] == ["ontology"]
    assert calls["ft"] == 0 and calls["llm"] == 1


def test_ontology_all_imprecise_no_fulltext(monkeypatch):
    # реальный refine с фолбэком (precise=False) -> запасной путь не вызывается
    from app import ontology as ontology_mod
    monkeypatch.setattr(ontology_mod, "_best_page", lambda *a, **k: None)
    monkeypatch.setattr(ontology_mod, "_shift_fallback_start", lambda db, sid, page: page)
    calls = _setup_ont(monkeypatch, _ONT_ROWS, fulltext=[_ft_hit(1, 1)])
    r = client.post("/api/chat", json={"message": "x", "mode": "ontology"})
    hits = r.json()["hits"]
    assert hits and all(h["precise"] is False and h["origin"] == "ontology" for h in hits)
    assert calls["ft"] == 0


def test_ontology_fts_missing_still_fulltext(monkeypatch):
    import sqlite3 as _sq
    calls = _setup_ont(monkeypatch, [], fulltext=[_ft_hit(1, 2)])

    def raise_op(db, q, limit=20):
        raise _sq.OperationalError("no such table: ontology_fts")

    monkeypatch.setattr(chat_mod, "search_ontology", raise_op)
    r = client.post("/api/chat", json={"message": "x", "mode": "ontology"})
    assert [h["origin"] for h in r.json()["hits"]] == ["fulltext"]
    assert calls["ft"] == 1


def test_ontology_fulltext_operational_error_is_empty(monkeypatch):
    import sqlite3 as _sq
    _setup_ont(monkeypatch, [])

    def raise_op(*a, **k):
        raise _sq.OperationalError("no such table: pages_fts")

    monkeypatch.setattr(chat_mod, "fulltext_fallback_hits", raise_op)
    r = client.post("/api/chat", json={"message": "x", "mode": "ontology"})
    assert r.status_code == 200 and r.json()["hits"] == []


_SPECIES = {1: "avian", 2: "swine", 3: None, 4: "swine"}
_REFINED = [_precise(1, 1), _precise(2, 2), _precise(3, 3), _precise(4, 4)]


def test_species_boost_swine_reorders_without_loss(monkeypatch):
    _setup_ont(monkeypatch, _ONT_ROWS, refined=_REFINED, species=_SPECIES)
    r = client.post("/api/chat", json={"message": "дозировка тилозина свиньям", "mode": "ontology"})
    ids = [h["source_id"] for h in r.json()["hits"]]
    assert ids == [2, 4, 3, 1]


def test_species_boost_avian(monkeypatch):
    _setup_ont(monkeypatch, _ONT_ROWS, refined=_REFINED, species=_SPECIES)
    r = client.post("/api/chat", json={"message": "дозировка тилозина бройлерам", "mode": "ontology"})
    assert [h["source_id"] for h in r.json()["hits"]] == [1, 3, 2, 4]


def test_species_no_species_keeps_order(monkeypatch):
    _setup_ont(monkeypatch, _ONT_ROWS, refined=_REFINED, species=_SPECIES)
    r = client.post("/api/chat", json={"message": "дозировка тилозина", "mode": "ontology"})
    assert [h["source_id"] for h in r.json()["hits"]] == [1, 2, 3, 4]


def test_species_applies_to_fulltext_before_cap(monkeypatch):
    ft = [_ft_hit(1, i) for i in range(10)] + [_ft_hit(2, 99)]
    _setup_ont(monkeypatch, [], fulltext=ft, species=_SPECIES)
    r = client.post("/api/chat", json={"message": "тилозин свиньям", "mode": "ontology"})
    hits = r.json()["hits"]
    assert len(hits) == 8 and hits[0]["source_id"] == 2


def test_health_reports_llm_configured(monkeypatch):
    monkeypatch.setattr(config, "LLM_CONFIGURED", False)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["llm_configured"] is False
