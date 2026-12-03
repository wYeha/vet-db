"""Atomic, persistent UTC-day reservations for every chat transport attempt.

Unknown outcomes keep their full reservation. Only complete, valid provider
usage can settle it; cached/reasoning detail counters are already included in
prompt/completion tokens and must never be added again. No I/O at import time.
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any

from . import config

_SCALE = 1_000_000_000
_MAX_INT = 2 ** 63 - 1
_PROTECTED_PATHS = (
    "DB_PATH", "HISTORY_DB_PATH", "VECTOR_DB_PATH", "VECTORS_DB_PATH",
    "EMBEDDING_DB_PATH", "EMBEDDING_BUDGET_DB_PATH", "RERANK_BUDGET_DB_PATH",
)
_SIDECARS = ("", "-wal", "-shm", "-journal")


class LLMBudgetError(RuntimeError):
    """Fixed public code, without paths, provider bodies or request data."""


class LLMBudgetExceeded(LLMBudgetError):
    pass


@dataclass(frozen=True)
class Reservation:
    path: Path
    id: str
    rate: Decimal


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _ledger_path() -> Path:
    try:
        raw = os.fspath(config.LLM_BUDGET_DB_PATH)
        if (not isinstance(raw, str) or not raw.strip() or raw == ":memory:"
                or raw.lower().startswith("file:") or "\0" in raw):
            raise ValueError
        path = Path(raw).resolve()
        if path.is_dir():
            raise ValueError
        own_paths = [Path(str(path) + suffix).resolve() for suffix in _SIDECARS]
        for name in _PROTECTED_PATHS:
            protected = getattr(config, name, None)
            if not protected:
                continue
            other = Path(protected).resolve()
            for suffix in _SIDECARS:
                forbidden = Path(str(other) + suffix).resolve()
                for own in own_paths:
                    if own == forbidden or (own.exists() and forbidden.exists() and own.samefile(forbidden)):
                        raise ValueError
        return path
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
        raise LLMBudgetError("llm_budget_path_invalid") from None


def _units(tokens: int, rate: Decimal) -> int:
    value = int((Decimal(tokens) * rate * _SCALE / 1000).to_integral_value(rounding=ROUND_CEILING))
    if not 0 <= value <= _MAX_INT:
        raise LLMBudgetError("llm_budget_invalid")
    return value


def estimate_tokens(payload: dict[str, Any]) -> int:
    """One UTF-8 byte per input token, plus explicit framing and output cap.

    Count the entire serialized payload, including tool definitions/arguments,
    roles and prior tool responses. JSON byte length overestimates text tokens.
    """
    try:
        completion = payload["max_tokens"]
        if type(completion) is not int or completion <= 0:
            raise ValueError
        wire = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        framing = 64 * (1 + len(payload["messages"]) + len(payload.get("tools") or []))
        tokens = len(wire) + framing + completion
        if tokens > _MAX_INT:
            raise ValueError
        return tokens
    except (KeyError, TypeError, ValueError, UnicodeError, OverflowError):
        raise LLMBudgetError("llm_budget_input_invalid") from None


@contextmanager
def _connection(path: Path):
    cx = None
    try:
        cx = sqlite3.connect(path, timeout=5)
        cx.execute("PRAGMA busy_timeout=5000")
        cx.execute("PRAGMA foreign_keys=ON")
        yield cx
    except (sqlite3.Error, OSError, OverflowError):
        raise LLMBudgetError("llm_budget_unavailable") from None
    finally:
        if cx is not None:
            cx.close()


def reserve(payload: dict[str, Any]) -> Reservation:
    """Commit before sending. BEGIN IMMEDIATE serializes independent workers."""
    path = _ledger_path()
    tokens = estimate_tokens(payload)
    try:
        budget = Decimal(str(config.LLM_DAILY_BUDGET_RUB))
        rate = Decimal(str(config.LLM_RUB_PER_1K_TOKENS))
        if not budget.is_finite() or not rate.is_finite() or budget < 0 or rate <= 0:
            raise ValueError
        cap = int((budget * _SCALE).to_integral_value(rounding=ROUND_FLOOR))
        if not 0 <= cap <= _MAX_INT:
            raise ValueError
    except (ValueError, TypeError, ArithmeticError):
        raise LLMBudgetError("llm_budget_invalid") from None
    cost = _units(tokens, rate)
    if cost > cap or cap == 0:
        raise LLMBudgetExceeded("llm_budget_exceeded")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise LLMBudgetError("llm_budget_unavailable") from None
    with _connection(path) as cx:
        cx.execute("BEGIN IMMEDIATE")
        # Do not use executescript here: it implicitly commits the reservation lock.
        cx.execute("CREATE TABLE IF NOT EXISTS llm_budget_daily ("
                   "day_utc TEXT PRIMARY KEY, attempts INTEGER NOT NULL CHECK(attempts>=0), "
                   "charged_nanorub INTEGER NOT NULL CHECK(charged_nanorub>=0), "
                   "actual_tokens INTEGER NOT NULL CHECK(actual_tokens>=0))")
        cx.execute("CREATE TABLE IF NOT EXISTS llm_budget_reservations ("
                   "id TEXT PRIMARY KEY, day_utc TEXT NOT NULL REFERENCES llm_budget_daily(day_utc), "
                   "reserved_tokens INTEGER NOT NULL, reserved_nanorub INTEGER NOT NULL, "
                   "charged_nanorub INTEGER NOT NULL, actual_tokens INTEGER)")
        day = _today()
        cx.execute("INSERT OR IGNORE INTO llm_budget_daily VALUES (?,0,0,0)", (day,))
        spent = cx.execute("SELECT charged_nanorub FROM llm_budget_daily WHERE day_utc=?", (day,)).fetchone()[0]
        if type(spent) is not int or spent < 0:
            raise LLMBudgetError("llm_budget_unavailable")
        if spent > cap - cost:
            raise LLMBudgetExceeded("llm_budget_exceeded")
        reservation = Reservation(path, uuid.uuid4().hex, rate)
        cx.execute("INSERT INTO llm_budget_reservations VALUES (?,?,?,?,?,NULL)",
                   (reservation.id, day, tokens, cost, cost))
        cx.execute("UPDATE llm_budget_daily SET attempts=attempts+1, charged_nanorub=charged_nanorub+? "
                   "WHERE day_utc=?", (cost, day))
        cx.commit()
    return reservation


def settle(reservation: Reservation, response: Any) -> None:
    """Idempotently replace this attempt's reservation with reported usage.

    Incomplete/malformed usage retains the full reserve. Settlement stays on the
    reserved UTC day and tariff, even if the request crosses midnight or a reload.
    """
    usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict):
        return
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if any(type(n) is not int or not 0 <= n <= _MAX_INT for n in (prompt, completion)):
        return
    tokens = prompt + completion
    # total_tokens may include billable tokens absent from older detail fields.
    total = usage.get("total_tokens", tokens)
    if type(total) is not int or not 0 <= total <= _MAX_INT or tokens > _MAX_INT:
        return
    tokens = max(tokens, total)
    cost = _units(tokens, reservation.rate)
    # Revalidate aliases before every writable connection, including settlement.
    if _ledger_path() != reservation.path:
        raise LLMBudgetError("llm_budget_path_invalid")
    with _connection(reservation.path) as cx:
        cx.execute("BEGIN IMMEDIATE")
        row = cx.execute("SELECT day_utc,charged_nanorub,actual_tokens FROM llm_budget_reservations WHERE id=?",
                         (reservation.id,)).fetchone()
        if row is None:
            raise LLMBudgetError("llm_budget_unavailable")
        day, reserved, actual = row
        if actual is not None:
            return
        cx.execute("UPDATE llm_budget_reservations SET actual_tokens=?,charged_nanorub=? WHERE id=?",
                   (tokens, cost, reservation.id))
        cx.execute("UPDATE llm_budget_daily SET charged_nanorub=charged_nanorub+?,actual_tokens=actual_tokens+? "
                   "WHERE day_utc=?", (cost - reserved, tokens, day))
        cx.commit()
