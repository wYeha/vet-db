"""Bounded, single-attempt reranking with a persistent UTC reservation ledger.

``rank`` returns every input index exactly once or raises a sanitized error.
Oversized input is rejected, never silently truncated. Scores are deliberately
not thresholded here: relevance gating belongs to the caller.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import sqlite3
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx

from . import config


class RerankError(Exception):
    """Public errors contain only a fixed code, never provider/request details."""

    def __init__(self, code: str, status: int = 503):
        self.code = code
        self.status = status
        super().__init__(code)


_SCALE = 1_000_000_000  # Integer nanorubles avoid floating-point budget drift.
_MAX_QUERY_CHARS = 4000
_MAX_SQLITE_INT = 2 ** 63 - 1
_usage: ContextVar[dict | None] = ContextVar("rerank_usage", default=None)


def reset_usage() -> None:
    """Clear request-local usage before retrieval (also cleared by rank)."""
    _usage.set(None)


def last_usage() -> dict | None:
    """Return a detached snapshot of this context's latest reserved attempt."""
    value = _usage.get()
    return dict(value) if value is not None else None


_PROTECTED_PATHS = (
    "DB_PATH", "HISTORY_DB_PATH", "VECTOR_DB_PATH", "VECTORS_DB_PATH",
    "EMBEDDING_DB_PATH", "EMBEDDING_BUDGET_DB_PATH",
)


@dataclass(frozen=True)
class _Settings:
    endpoint: str
    key: str
    model: str
    timeout: float
    max_documents: int
    max_document_chars: int
    max_total_chars: int
    ledger: Path
    budget_units: int
    rate: Decimal
    request_limit: int


def _positive_number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return value


def _positive_int(value):
    if type(value) is not int or not 0 < value <= _MAX_SQLITE_INT:
        raise ValueError
    return value


def _integer_units(value: Decimal, *, round_up: bool = False) -> int:
    numerator, denominator = value.as_integer_ratio()
    numerator *= _SCALE
    return (numerator + denominator - 1) // denominator if round_up else numerator // denominator


def _ledger_path() -> Path:
    """Resolve symlinks and reject aliases (including hard links and sidecars)."""
    try:
        raw = config.RERANK_BUDGET_DB_PATH
        if not isinstance(raw, (str, os.PathLike)) or not os.fspath(raw):
            raise ValueError
        raw = os.fspath(raw)
        if not isinstance(raw, str) or raw == ":memory:" or raw.lower().startswith("file:") or "\0" in raw:
            raise ValueError
        path = Path(raw).resolve()
        if path.is_dir():
            raise ValueError
        for name in _PROTECTED_PATHS:
            protected = getattr(config, name, None)
            if not protected:
                continue
            other = Path(protected).resolve()
            candidates = [other, *(Path(str(other) + suffix) for suffix in ("-wal", "-shm", "-journal"))]
            own_paths = [path, *(Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))]
            for own in own_paths:
                for forbidden in candidates:
                    if own == forbidden or (own.exists() and forbidden.exists() and own.samefile(forbidden)):
                        raise ValueError
        return path
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
        raise RerankError("rerank_budget_path_invalid") from None


def _settings() -> _Settings:
    enabled = getattr(config, "RERANK_ENABLED", True)
    if enabled is False:
        raise RerankError("rerank_disabled")
    try:
        if enabled is not True:
            raise ValueError
        base = getattr(config, "RERANK_BASE_URL", "") or getattr(config, "LLM_BASE_URL", "")
        key = getattr(config, "RERANK_API_KEY", "") or getattr(config, "LLM_API_KEY", "")
        model = getattr(config, "RERANK_MODEL", "cohere/rerank-5-fast")
        if not all(isinstance(value, str) and value.strip() for value in (base, key, model)):
            raise ValueError
        if any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise ValueError
        url = httpx.URL(base)
        if (url.scheme not in ("http", "https") or not url.host or url.userinfo
                or url.query or url.fragment or base != base.strip()):
            raise ValueError
        endpoint = base.rstrip("/")
        if url.path in ("", "/"):
            endpoint += "/api/v1"
        timeout = _positive_number(getattr(config, "RERANK_TIMEOUT", 15))
        budget = Decimal(str(_positive_number(getattr(config, "RERANK_DAILY_BUDGET_RUB", 1))))
        budget_units = _integer_units(budget)
        if not 0 < budget_units <= _MAX_SQLITE_INT:
            raise ValueError
        rate = Decimal(str(_positive_number(getattr(config, "RERANK_RUB_PER_1K_TOKENS", .003))))
        max_documents = _positive_int(getattr(config, "RERANK_MAX_DOCUMENTS", 24))
        max_document_chars = _positive_int(getattr(config, "RERANK_MAX_DOCUMENT_CHARS", 2200))
        max_total_chars = _positive_int(getattr(config, "RERANK_MAX_TOTAL_CHARS", 44000))
        request_limit = _positive_int(getattr(config, "RERANK_DAILY_REQUEST_LIMIT", 100))
    except (ValueError, TypeError, OverflowError, httpx.InvalidURL):
        raise RerankError("rerank_not_configured") from None
    return _Settings(endpoint + "/rerank", key, model, timeout, max_documents,
                     max_document_chars, max_total_chars, _ledger_path(),
                     budget_units, rate, request_limit)


def configured() -> bool:
    try:
        _settings()
        return True
    except RerankError:
        return False


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _reserve(settings: _Settings, tokens: int) -> dict:
    # Round each reservation UP; round the daily cap DOWN. No refunds, including
    # invalid JSON, timeouts, redirects, provider errors, and unknown outcomes.
    cost = _integer_units(Decimal(tokens) * settings.rate / 1000, round_up=True)
    if cost <= 0 or cost > settings.budget_units:
        raise RerankError("rerank_budget_exceeded", 429)
    cx = None
    try:
        settings.ledger.parent.mkdir(parents=True, exist_ok=True)
        cx = sqlite3.connect(settings.ledger, timeout=5)
        cx.execute("BEGIN IMMEDIATE")
        cx.execute("CREATE TABLE IF NOT EXISTS rerank_budget_daily ("
                   "day_utc TEXT PRIMARY KEY, attempts INTEGER NOT NULL CHECK(attempts>=0), "
                   "reserved_nanorub INTEGER NOT NULL CHECK(reserved_nanorub>=0))")
        day = _today()
        cx.execute("INSERT OR IGNORE INTO rerank_budget_daily VALUES (?,0,0)", (day,))
        attempts, reserved = cx.execute(
            "SELECT attempts,reserved_nanorub FROM rerank_budget_daily WHERE day_utc=?", (day,)
        ).fetchone()
        if type(attempts) is not int or type(reserved) is not int or attempts < 0 or reserved < 0:
            raise RerankError("rerank_budget_unavailable")
        if attempts >= settings.request_limit or reserved > settings.budget_units - cost:
            raise RerankError("rerank_budget_exceeded", 429)
        cx.execute("UPDATE rerank_budget_daily SET attempts=attempts+1, "
                   "reserved_nanorub=reserved_nanorub+? WHERE day_utc=?", (cost, day))
        cx.execute("CREATE TABLE IF NOT EXISTS rerank_usage_attempts ("
                   "attempt_id TEXT PRIMARY KEY, day_utc TEXT NOT NULL, model TEXT NOT NULL, "
                   "documents INTEGER NOT NULL, document_chars INTEGER NOT NULL, "
                   "reserved_tokens INTEGER NOT NULL, reported_total_tokens BLOB, "
                   "outcome TEXT NOT NULL CHECK(outcome IN ('reserved','success',"
                   "'rerank_network_error','rerank_provider_rate_limit',"
                   "'rerank_provider_error','rerank_response_invalid')))")
        pending = _usage.get() or {}
        attempt = dict(attempt_id=str(uuid.uuid4()), model=settings.model,
                       documents=pending.get("documents", 0),
                       document_chars=pending.get("document_chars", 0),
                       reserved_tokens=tokens, reported_total_tokens=None, outcome="reserved")
        cx.execute("INSERT INTO rerank_usage_attempts VALUES (?,?,?,?,?,?,?,?)",
                   (attempt["attempt_id"], day, settings.model, attempt["documents"],
                    attempt["document_chars"], tokens, None, "reserved"))
        cx.commit()
        return attempt
    except (sqlite3.Error, OSError, OverflowError):
        raise RerankError("rerank_budget_unavailable") from None
    finally:
        if cx is not None:
            cx.close()


def _reject_constant(_):
    raise ValueError


def _reported_tokens(content: bytes) -> int | None:
    try:
        body = json.loads(content, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        usage = body.get("usage") if isinstance(body, dict) else None
        value = usage.get("total_tokens") if isinstance(usage, dict) else None
        return value if type(value) is int and value >= 0 else None
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None


def _finish_usage(settings: _Settings, outcome: str, reported: int | None) -> None:
    attempt = last_usage()
    if attempt is None:
        return
    attempt.update(outcome=outcome, reported_total_tokens=reported)
    _usage.set(attempt)
    # Reporting must never hide a valid result or replace a sanitized error.
    # Keep oversized JSON integers exactly, rather than inventing unknown/zero.
    cx = None
    try:
        cx = sqlite3.connect(settings.ledger, timeout=5)
        with cx:
            cx.execute("UPDATE rerank_usage_attempts SET outcome=?, reported_total_tokens=? "
                       "WHERE attempt_id=?", (outcome, reported if reported is None or
                       reported <= _MAX_SQLITE_INT else str(reported), attempt["attempt_id"]))
    except (sqlite3.Error, OSError, OverflowError):
        pass
    finally:
        if cx is not None:
            cx.close()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _parse_results(content: bytes, count: int) -> list[tuple[int, float]]:
    try:
        body = json.loads(content, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            raise ValueError
        results = body["results"]
        if len(results) != count:
            raise ValueError
        seen = set()
        ranked = []
        for item in results:
            if not isinstance(item, dict):
                raise ValueError
            index, score = item.get("index"), item.get("relevance_score")
            if type(index) is not int or not 0 <= index < count or index in seen:
                raise ValueError
            if type(score) not in (int, float) or not 0 <= score <= 1:
                raise ValueError
            score = float(score)
            if not math.isfinite(score):
                raise ValueError
            seen.add(index)
            ranked.append((index, score))
        return sorted(ranked, key=lambda pair: (-pair[1], pair[0]))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise RerankError("rerank_response_invalid", 502) from None


def rank(query: str, documents: list[str]) -> list[tuple[int, float]]:
    """Rerank at most configured limits, with query <= 4000 characters.

    The aggregate character limit applies to documents. Each query/document
    must be nonempty UTF-8 text. Empty documents returns [] without a request.
    Byte-token reservation counts the query once per document plus framing;
    optional provider usage never reduces the conservative reservation.
    """
    reset_usage()
    settings = _settings()
    if (not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_CHARS
            or not isinstance(documents, (list, tuple)) or len(documents) > settings.max_documents):
        raise RerankError("rerank_input_invalid", 422)
    # Snapshot mutable caller input before validation, reservation, and sending.
    documents = list(documents)
    if (any(not isinstance(doc, str) or not doc.strip() or len(doc) > settings.max_document_chars for doc in documents)
            or sum(map(len, documents)) > settings.max_total_chars):
        raise RerankError("rerank_input_invalid", 422)
    try:
        query_bytes = len(query.encode("utf-8"))
        document_bytes = sum(len(doc.encode("utf-8")) for doc in documents)
    except UnicodeError:
        raise RerankError("rerank_input_invalid", 422) from None
    if not documents:
        return []
    tokens = document_bytes + len(documents) * query_bytes + 64 * (len(documents) + 1)
    _usage.set(dict(documents=len(documents), document_chars=sum(map(len, documents))))
    try:
        attempt = _reserve(settings, tokens)
    except RerankError:
        reset_usage()
        raise
    _usage.set(attempt)
    reported = None
    try:
        with httpx.Client(timeout=settings.timeout, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                settings.endpoint,
                headers={"Authorization": "Bearer " + settings.key},
                json={"model": settings.model, "query": query, "documents": documents, "top_n": len(documents)},
            )
        reported = _reported_tokens(response.content)
        if response.status_code == 429:
            raise RerankError("rerank_provider_rate_limit", 429)
        if response.status_code != 200:
            raise RerankError("rerank_provider_error", 502)
        result = _parse_results(response.content, len(documents))
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        _finish_usage(settings, "rerank_network_error", reported)
        raise RerankError("rerank_network_error", 502) from None
    except RerankError as error:
        _finish_usage(settings, error.code, reported)
        raise
    _finish_usage(settings, "success", reported)
    return result
