"""One embedding request, persistent reservation guard, bounded query cache."""
from __future__ import annotations

import datetime
import hashlib
import math
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

import httpx

from . import config
from .vectors import DIMENSION, MODEL, VectorError, normalize


class EmbeddingError(VectorError):
    pass


def configured():
    try:
        url = httpx.URL(config.EMBEDDING_BASE_URL)
        if (url.scheme not in ("http", "https") or not url.host or url.userinfo
                or url.query or url.fragment):
            return False
    except (httpx.InvalidURL, TypeError):
        return False
    return bool(config.EMBEDDING_BASE_URL and config.EMBEDDING_API_KEY
                and config.EMBEDDING_MODEL == MODEL
                and math.isfinite(config.EMBEDDING_TIMEOUT) and config.EMBEDDING_TIMEOUT > 0
                and math.isfinite(config.EMBEDDING_DAILY_BUDGET_RUB) and config.EMBEDDING_DAILY_BUDGET_RUB > 0
                and math.isfinite(config.EMBEDDING_RUB_PER_1K_TOKENS) and config.EMBEDDING_RUB_PER_1K_TOKENS > 0
                and config.EMBEDDING_DAILY_REQUEST_LIMIT > 0)


def _today():
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _ledger():
    path = Path(config.EMBEDDING_BUDGET_DB_PATH).resolve()
    if path in {Path(config.DB_PATH).resolve(), Path(config.VECTOR_DB_PATH).resolve(),
                Path(config.HISTORY_DB_PATH).resolve()}:
        raise EmbeddingError("embedding_budget_path_invalid", 503)
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path, timeout=5)
    cx.execute("CREATE TABLE IF NOT EXISTS embedding_budget_daily ("
               "day_utc TEXT PRIMARY KEY, attempts INTEGER NOT NULL, "
               "reserved_rub REAL NOT NULL, actual_tokens INTEGER NOT NULL)")
    return cx


def reserve(tokens):
    """Count attempts and reserve upper byte-token estimate under SQLite's write lock.

    Reservations survive failures and are never refunded after network uncertainty.
    """
    day = _today()
    cost = tokens * config.EMBEDDING_RUB_PER_1K_TOKENS / 1000
    cx = None
    try:
        cx = _ledger()
        cx.execute("BEGIN IMMEDIATE")
        cx.execute("INSERT OR IGNORE INTO embedding_budget_daily VALUES (?,0,0,0)", (day,))
        attempts, reserved = cx.execute(
            "SELECT attempts,reserved_rub FROM embedding_budget_daily WHERE day_utc=?", (day,)
        ).fetchone()
        if attempts >= config.EMBEDDING_DAILY_REQUEST_LIMIT or reserved + cost > config.EMBEDDING_DAILY_BUDGET_RUB:
            raise EmbeddingError("embedding_budget_exceeded", 429)
        cx.execute("UPDATE embedding_budget_daily SET attempts=attempts+1,reserved_rub=reserved_rub+? WHERE day_utc=?", (cost, day))
        cx.commit()
        return day, tokens
    except (sqlite3.Error, OSError):
        raise EmbeddingError("embedding_budget_unavailable", 503) from None
    finally:
        if cx is not None:
            cx.close()


def account(reservation, actual_tokens):
    day, estimated = reservation
    cx = None
    try:
        cx = _ledger()
        cx.execute("BEGIN IMMEDIATE")
        # Provider usage above the upper estimate closes this UTC day's budget.
        cx.execute("UPDATE embedding_budget_daily SET actual_tokens=actual_tokens+?, "
                   "reserved_rub=CASE WHEN ? THEN MAX(reserved_rub,?) ELSE reserved_rub END WHERE day_utc=?",
                   (actual_tokens, actual_tokens > estimated, config.EMBEDDING_DAILY_BUDGET_RUB, day))
        cx.commit()
    except (sqlite3.Error, OSError):
        raise EmbeddingError("embedding_budget_unavailable", 503) from None
    finally:
        if cx is not None:
            cx.close()


_cache = OrderedDict()
_cache_lock = threading.Lock()


def embed_query(q, model=MODEL):
    if not configured() or model != config.EMBEDDING_MODEL:
        raise EmbeddingError("embedding_not_configured", 503)
    text = config.EMBEDDING_INSTRUCTION_PREFIX + q.strip()
    if not q.strip() or len(q) > 2000 or len(text.encode("utf-8")) > config.EMBEDDING_MAX_INPUT_BYTES:
        raise EmbeddingError("embedding_input_invalid", 422)
    key = hashlib.sha256((config.EMBEDDING_BASE_URL + "\0" + config.EMBEDDING_API_KEY + "\0" + model + "\0" + text).encode()).digest()
    with _cache_lock:
        if config.EMBEDDING_CACHE_SIZE and key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    reservation = reserve(len(text.encode("utf-8")) + 64)
    try:
        with httpx.Client(timeout=config.EMBEDDING_TIMEOUT, follow_redirects=False) as client:
            response = client.post(config.EMBEDDING_BASE_URL + "/embeddings",
                                   headers={"Authorization": "Bearer " + config.EMBEDDING_API_KEY},
                                   json={"model": model, "input": text, "encoding_format": "float"})
        if response.status_code == 429:
            raise EmbeddingError("embedding_provider_rate_limit", 429)
        if response.status_code != 200:
            raise EmbeddingError("embedding_provider_error", 502)
        body = response.json()
        if (not isinstance(body, dict) or not isinstance(body.get("model"), str)
                or body["model"].casefold() != model.casefold()):
            raise ValueError
        data = body.get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise ValueError
        value = data[0].get("embedding")
        if (not isinstance(value, list) or len(value) != DIMENSION
                or any(type(v) not in (int, float) for v in value)):
            raise ValueError
        vector = normalize(value)
        usage = body.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                raise ValueError
            tokens = usage.get("total_tokens", usage.get("prompt_tokens"))
            if type(tokens) is not int or not 0 <= tokens < 2 ** 63:
                raise ValueError
            account(reservation, tokens)
    except httpx.HTTPError:
        raise EmbeddingError("embedding_network_error", 502) from None
    except (ValueError, TypeError, OverflowError):
        raise EmbeddingError("embedding_response_invalid", 502) from None
    except VectorError as exc:
        if isinstance(exc, EmbeddingError):
            raise
        raise EmbeddingError("embedding_response_invalid", 502) from None
    with _cache_lock:
        if config.EMBEDDING_CACHE_SIZE:
            _cache[key] = vector
            _cache.move_to_end(key)
            while len(_cache) > config.EMBEDDING_CACHE_SIZE:
                _cache.popitem(last=False)
    return vector
