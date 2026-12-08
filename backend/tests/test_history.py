"""Юнит-тесты истории чатов на МОКЕ LLM и изолированной временной history.db.

Проверяют: сохранение user/assistant после /api/chat, создание беседы без
conversation_id, продолжение существующего треда, список бесед (порядок,
message_count), сообщения беседы (порядок, 404), устойчивость к ошибке записи.

history.db перенаправляется на tmp_path через monkeypatch — боевая БД не трогается.
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

os.environ["PYTHON_DOTENV_DISABLED"] = "1"

import pytest
from fastapi.testclient import TestClient

from app import config, db as index_db, history
from app.main import app
from app.routers import chat as chat_mod, conversations as conversations_mod
from app.schemas import ChatRequest, ChatUsage, SearchHit

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # Отдельная временная БД истории на каждый тест.
    db = tmp_path / "history.db"
    monkeypatch.setattr(config, "HISTORY_DB_PATH", str(db))
    monkeypatch.setattr(history, "HISTORY_DB_PATH", str(db))
    for name in ("LLM_BUDGET_DB_PATH", "VECTOR_DB_PATH", "EMBEDDING_BUDGET_DB_PATH", "RERANK_BUDGET_DB_PATH"):
        monkeypatch.setattr(config, name, str(tmp_path / (name + ".db")))
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)
    monkeypatch.setattr(config, "RERANK_ENABLED", False)
    path = str(tmp_path / "index.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(index_db, "DB_PATH", path)
    with sqlite3.connect(path) as cx:
        cx.executescript("""
            CREATE TABLE sources(id INTEGER PRIMARY KEY, title TEXT, description TEXT, num_pages INTEGER);
            CREATE VIRTUAL TABLE pages_fts USING fts5(markdown,source_id UNINDEXED,source_title UNINDEXED,page_index UNINDEXED);
            CREATE VIRTUAL TABLE ontology_fts USING fts5(chapter_title,summary,source_id UNINDEXED,
                source_slug UNINDEXED,source_title UNINDEXED,page_index UNINDEXED,kind UNINDEXED);
        """)
    history.init_schema()

    # Сконфигурированный ассистент + inline-режим (2 LLM-вызова: keywords + ответ).
    monkeypatch.setattr(config, "LLM_CONFIGURED", True)
    monkeypatch.setattr(config, "LLM_TOOL_MODE", "inline")
    monkeypatch.setattr(config, "LLM_DAILY_BUDGET_RUB", 100.0)

    # Детерминированный поиск: один хит (для inline-пути, mode=None).
    monkeypatch.setattr(
        chat_mod, "_run_search",
        lambda *a, **k: [
            SearchHit(type="page", source_id=1, source_title="Книга",
                      page_index=4, snippet="<mark>текст</mark>", score=-1.0)
        ],
    )
    # Детерминированная онтология: один хит (для дефолтного mode=ontology).
    monkeypatch.setattr(
        chat_mod, "search_ontology",
        lambda *a, **k: [{
            "source_id": 1, "source_slug": "book1", "source_title": "Книга",
            "chapter_title": "Глава", "page_index": 4, "kind": "chapter",
            "snippet": "<mark>текст</mark>", "score": -1.0,
        }],
    )
    yield


def _mock_llm(monkeypatch, answer="Нашёл источник."):
    responses = [
        {"choices": [{"message": {"role": "assistant", "content": "ключевые слова"}}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        {"choices": [{"message": {"role": "assistant", "content": answer}}],
         "usage": {"prompt_tokens": 20, "completion_tokens": 8}},
    ]
    calls = {"n": 0}

    def fake(messages, tools=None, tool_choice=None):
        i = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        return responses[i]

    monkeypatch.setattr(chat_mod.llm, "chat_completion", fake)


def test_chat_creates_conversation_and_saves_two_messages(monkeypatch):
    # mode=None → inline-путь с текстовым ответом модели (персист проверяем на нём).
    _mock_llm(monkeypatch, "Ответ 1.")
    r = client.post("/api/chat", json={"message": "антибиотик для собаки", "mode": None})
    assert r.status_code == 200
    body = r.json()
    conv_id = body["conversation_id"]
    assert conv_id > 0

    # список видит беседу с 2 сообщениями
    lst = client.get("/api/conversations").json()
    assert len(lst) == 1
    assert lst[0]["id"] == conv_id
    assert lst[0]["message_count"] == 2
    assert lst[0]["title"] == "антибиотик для собаки"

    # сообщения по порядку: user → assistant, у assistant сохранены hits
    detail = client.get(f"/api/conversations/{conv_id}").json()
    msgs = detail["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "антибиотик для собаки"
    assert msgs[1]["content"] == "Ответ 1."
    assert len(msgs[1]["hits"]) == 1
    assert msgs[1]["hits"][0]["source_id"] == 1
    assert msgs[1]["usage"] is not None


def test_selected_evidence_roundtrips_history_without_model_call(monkeypatch):
    monkeypatch.setattr(chat_mod.llm, "chat_completion", lambda *a, **k: pytest.fail("must not call model"))
    quote = "Выбранный **отрывок** страницы. [...] Другой отрывок & данные."
    hit = SearchHit(type="page", source_id=1, page_index=4, precise=True, evidence=quote)
    conversation_id = chat_mod._persist_history(
        ChatRequest(message="вопрос", mode="hybrid"), "", [hit], ChatUsage(),
    )
    response = client.get(f"/api/conversations/{conversation_id}")
    assert response.status_code == 200
    stored = response.json()["messages"][-1]["hits"][0]
    assert stored["evidence"] == quote
    assert stored["page_index"] == 4


def test_ontology_mode_persists_hits_with_empty_answer(monkeypatch):
    # Дефолтный mode=ontology: модель выводов не пишет (answer=""), но user- и
    # assistant-реплики сохраняются, и у assistant в истории лежат хиты.
    _mock_llm(monkeypatch)  # 1-й ответ (ключевые слова) — этого достаточно
    r = client.post("/api/chat", json={"message": "стрептококкоз"})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == ""
    assert len(body["hits"]) == 1
    conv_id = body["conversation_id"]

    detail = client.get(f"/api/conversations/{conv_id}").json()
    msgs = detail["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["content"] == ""
    assert len(msgs[1]["hits"]) == 1
    assert msgs[1]["hits"][0]["source_id"] == 1


def test_continue_existing_conversation(monkeypatch):
    _mock_llm(monkeypatch, "Первый.")
    first = client.post("/api/chat", json={"message": "вопрос 1", "mode": None}).json()
    conv_id = first["conversation_id"]

    _mock_llm(monkeypatch, "Второй.")
    second = client.post(
        "/api/chat", json={"message": "вопрос 2", "conversation_id": conv_id, "mode": None}
    ).json()
    assert second["conversation_id"] == conv_id

    # один тред, 4 сообщения по порядку
    lst = client.get("/api/conversations").json()
    assert len(lst) == 1
    assert lst[0]["message_count"] == 4

    msgs = client.get(f"/api/conversations/{conv_id}").json()["messages"]
    assert [m["content"] for m in msgs] == ["вопрос 1", "Первый.", "вопрос 2", "Второй."]


def test_unknown_conversation_id_starts_new_thread(monkeypatch):
    _mock_llm(monkeypatch)
    r = client.post("/api/chat", json={"message": "привет", "conversation_id": 9999})
    assert r.status_code == 200
    # несуществующий id → создана новая беседа (не 9999)
    assert r.json()["conversation_id"] != 9999
    assert client.get("/api/conversations/9999").status_code == 404


def test_list_order_newest_first(monkeypatch):
    _mock_llm(monkeypatch)
    a = client.post("/api/chat", json={"message": "первая беседа"}).json()["conversation_id"]
    b = client.post("/api/chat", json={"message": "вторая беседа"}).json()["conversation_id"]
    lst = client.get("/api/conversations").json()
    assert [c["id"] for c in lst] == [b, a]


def test_get_conversation_404(monkeypatch):
    r = client.get("/api/conversations/12345")
    assert r.status_code == 404


def test_history_write_error_does_not_break_response(monkeypatch):
    _mock_llm(monkeypatch, "Ответ несмотря на сбой.")

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(history, "create_conversation", boom)

    r = client.post("/api/chat", json={"message": "тест сбоя записи", "mode": None})
    assert r.status_code == 200
    assert r.json()["answer"] == "Ответ несмотря на сбой."
    # ничего не сохранилось, но ответ отдан
    assert client.get("/api/conversations").json() == []


def test_pagination_limit_validation(monkeypatch):
    r = client.get("/api/conversations", params={"limit": 999})
    assert r.status_code == 422  # limit <= 200


@pytest.mark.parametrize("answer", ["", "Смотрите источники."])
@pytest.mark.parametrize("has_hits", [False, True])
def test_regression_fallback_notice_survives_history_reload(monkeypatch, answer, has_hits):
    hits = [SearchHit(type="page", source_id=1, page_index=4, origin="fulltext")] if has_hits else []
    usage = ChatUsage(tokens_prompt=10, tokens_completion=5, tool_calls=1)
    conv_id = chat_mod._persist_history(
        ChatRequest(message="вопрос", mode="hybrid"), answer, hits, usage,
        ["embedding_provider_rate_limit"],
    )
    # A history read has no retrieval mode; it must retain the notice on any screen.
    monkeypatch.setattr(config, "ONTOLOGY_USE_VECTORS", False)
    messages = conversations_mod.get_conversation(conv_id).messages
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].content == "вопрос"
    assert messages[1].content == (answer + "\n\n" + chat_mod._VECTOR_FALLBACK_NOTICE).strip()
    assert messages[1].hits == hits and messages[1].usage == usage
    assert "embedding_provider_rate_limit" not in messages[1].content


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("content", ["", "Сохранённый ответ."])
def test_regression_legacy_preparations_do_not_break_history(mixed, content):
    conv_id = history.create_conversation("Старая беседа")
    hits = [{"type": "preparation", "ref_id": 9, "title": "Препарат"}]
    book = {"type": "page", "source_id": 7, "page_index": 3,
            "source_title": "Книга", "precise": True, "origin": "ontology"}
    if mixed:
        hits.append(book)
    history.add_message(conv_id, "assistant", content, hits_json=json.dumps(hits))
    result = conversations_mod.get_conversation(conv_id).messages[0]
    assert result.hits == ([SearchHit(**book)] if mixed else [])
    assert result.content == (content or ("" if mixed else "Результаты каталога препаратов больше недоступны."))


def test_legacy_preparation_history_loads_200():
    conv_id = history.create_conversation("Старая беседа")
    history.add_message(conv_id, "assistant", "", hits_json=json.dumps([
        {"type": "preparation", "ref_id": 9, "title": "Препарат"},
        {"type": "page", "source_id": 7, "page_index": 3, "source_title": "Книга"},
    ]))
    response = client.get(f"/api/conversations/{conv_id}")
    assert response.status_code == 200
    hits = response.json()["messages"][0]["hits"]
    assert len(hits) == 1 and hits[0]["type"] == "page" and hits[0]["source_id"] == 7


def test_import_main_has_no_sqlite_side_effects(tmp_path):
    script = """
import sqlite3
def forbidden(*args, **kwargs):
    raise AssertionError('SQLite opened at import')
sqlite3.connect = forbidden
import app.main
print('import safe')
"""
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "HISTORY_DB_PATH": str(tmp_path / "absent" / "history.db")}
    result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "import safe"
    assert not (tmp_path / "absent").exists()


def test_lifespan_initializes_history_and_health_hides_paths(monkeypatch, tmp_path):
    from app import main, vectors

    target = tmp_path / "lifespan" / "history.db"
    monkeypatch.setattr(history, "HISTORY_DB_PATH", str(target))
    monkeypatch.setattr(config, "HISTORY_DB_PATH", str(target))
    monkeypatch.setattr(vectors.store, "get", lambda: None)
    assert not target.exists()
    with TestClient(main.app) as live:
        assert target.exists()
        assert live.get("/api/conversations").json() == []
        body = live.get("/api/health").json()
    assert "db_path" not in body and "history_db_path" not in body
    assert body["db_exists"] is True and body["history_db_exists"] is True
    assert body["status"] == "ok"
    assert {"s3_configured", "llm_configured", "vector_enabled", "vector_configured",
            "vector_index_ready", "vector_status"} <= body.keys()


def test_wal_is_initialized_once_and_connection_pragmas_are_applied(monkeypatch):
    statements = []
    connect = history._connect

    def traced():
        cx = connect()
        cx.set_trace_callback(statements.append)
        return cx

    monkeypatch.setattr(history, "_connect", traced)
    history.init_schema()
    statements.clear()
    conv = history.create_conversation("test")
    history.add_message(conv, "user", "hello")
    assert history.list_conversations()[0]["message_count"] == 1
    assert not any("journal_mode" in sql.lower() for sql in statements)
    with history.connection() as cx:
        assert cx.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert cx.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert cx.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            cx.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(999,'user','x','now')")


def test_list_counts_messages_only_for_paginated_rows(monkeypatch):
    ids = [history.create_conversation(str(n)) for n in range(40)]
    for conv in ids:
        history.add_message(conv, "user", "hello")
    connect = history._connect
    reads = []
    statements = []

    def traced():
        cx = connect()
        cx.create_function("count_visit", 1, lambda value: (reads.append(value) or 1))
        cx.set_trace_callback(statements.append)
        return cx

    # A view makes every counted message observable, without timing assertions.
    with history.connection() as cx:
        cx.execute("ALTER TABLE messages RENAME TO stored_messages")
        cx.execute("CREATE VIEW messages AS SELECT * FROM stored_messages WHERE count_visit(id)")
        cx.commit()
    monkeypatch.setattr(history, "_connect", traced)
    result = history.list_conversations(limit=3, offset=4)
    assert [row["id"] for row in result] == list(reversed(ids))[4:7]
    assert [row["message_count"] for row in result] == [1, 1, 1]
    assert len(reads) == 3
    query = next(sql for sql in statements if "SELECT c.id" in sql)
    with history.connection() as cx:
        plan = " ".join(str(tuple(row)) for row in cx.execute("EXPLAIN QUERY PLAN " + query))
    assert "idx_conversations_updated" in plan
    assert "idx_messages_conv" in plan


def test_list_ties_are_stable_and_schema_migrates_idempotently():
    ids = [history.create_conversation(str(n)) for n in range(4)]
    with history.connection() as cx:
        cx.execute("UPDATE conversations SET updated_at='2026-12-03T00:00:00+00:00'")
        cx.execute("DROP INDEX idx_conversations_updated")
        cx.commit()
    history.init_schema()
    history.init_schema()
    assert [row["id"] for row in history.list_conversations(limit=2, offset=1)] == ids[-2:0:-1]
