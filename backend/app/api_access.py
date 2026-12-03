"""Project-scoped credentials and atomic quotas for the external read-only API."""
import datetime
import hashlib
import hmac
import os
import secrets
import sqlite3
import uuid
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import Header, HTTPException
from . import config


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def path():
    result = Path(os.environ.get("VETAI_API_DB_PATH", str(Path(config.DB_PATH).parent / "api_access.db"))).resolve()
    for name in ("DB_PATH", "HISTORY_DB_PATH", "VECTOR_DB_PATH", "EMBEDDING_BUDGET_DB_PATH", "RERANK_BUDGET_DB_PATH", "LLM_BUDGET_DB_PATH"):
        value = getattr(config, name, None)
        if not value:
            continue
        other = Path(value).resolve()
        for suffix in ("", "-wal", "-shm", "-journal"):
            forbidden = Path(str(other) + suffix)
            for own_suffix in ("", "-wal", "-shm", "-journal"):
                own = Path(str(result) + own_suffix)
                if own == forbidden or (own.exists() and forbidden.exists() and own.samefile(forbidden)):
                    raise ValueError("API store must be separate from corpus, history and budgets")
    return result


@contextmanager
def connection():
    cx = sqlite3.connect(path(), timeout=5)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=5000")
    try:
        yield cx
    finally:
        cx.close()


def init_schema():
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with connection() as cx:
        cx.execute("PRAGMA journal_mode=WAL")
        cx.executescript("""
        CREATE TABLE IF NOT EXISTS api_projects(
          id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL,
          active INTEGER NOT NULL DEFAULT 1, daily_requests INTEGER NOT NULL,
          daily_budget_units INTEGER NOT NULL, request_reserve_units INTEGER NOT NULL,
          max_concurrency INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS api_daily(
          project_id TEXT NOT NULL, day TEXT NOT NULL, attempts INTEGER NOT NULL,
          reserved_units INTEGER NOT NULL, PRIMARY KEY(project_id,day));
        CREATE TABLE IF NOT EXISTS api_requests(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, day TEXT NOT NULL,
          query_hash TEXT NOT NULL, started_at TEXT NOT NULL, expires_at REAL NOT NULL,
          finished_at TEXT, status TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS api_requests_active ON api_requests(project_id,status,expires_at);
        """)
        cx.commit()


def create_project(name, daily_requests=100, daily_budget_rub=20, request_reserve_rub=1, max_concurrency=2):
    import math
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ValueError("Project name required (max 120 chars)")
    if type(daily_requests) is not int or not 1 <= daily_requests <= 100000:
        raise ValueError("Invalid daily request quota")
    if type(max_concurrency) is not int or not 1 <= max_concurrency <= 32:
        raise ValueError("Invalid concurrency")
    for value in (daily_budget_rub, request_reserve_rub):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 100000:
            raise ValueError("Invalid budget reservation")
    budget, reserve = round(daily_budget_rub * 1000000), round(request_reserve_rub * 1000000)
    if not 0 < reserve <= budget:
        raise ValueError("Request reservation must fit daily budget")
    init_schema()
    key = "vetai_" + secrets.token_urlsafe(32)
    project_id = uuid.uuid4().hex
    with connection() as cx:
        cx.execute("INSERT INTO api_projects VALUES(?,?,?,1,?,?,?,?,?)",
                   (project_id, name.strip(), hashlib.sha256(key.encode()).hexdigest(), daily_requests,
                    budget, reserve, max_concurrency, now().isoformat()))
        cx.commit()
    return project_id, key


def revoke(project_id):
    with connection() as cx:
        changed = cx.execute("UPDATE api_projects SET active=0 WHERE id=?", (project_id,)).rowcount
        cx.commit()
        return bool(changed)


def authenticate(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer ") or len(authorization) > 256:
        raise HTTPException(401, "API key required", headers={"WWW-Authenticate": "Bearer"})
    key = authorization[7:]
    digest = hashlib.sha256(key.encode()).hexdigest()
    try:
        with connection() as cx:
            row = cx.execute("SELECT * FROM api_projects WHERE key_hash=? AND active=1", (digest,)).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Project access store unavailable") from None
    if row is None or not hmac.compare_digest(row["key_hash"], digest):
        raise HTTPException(401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"})
    return dict(row)


def acquire(project, question):
    instant = now()
    day, stamp = instant.date().isoformat(), instant.timestamp()
    request_id = uuid.uuid4().hex
    try:
        with connection() as cx:
            cx.execute("BEGIN IMMEDIATE")
            # Re-read quotas/revocation after waiting for the writer lock.
            row = cx.execute("SELECT * FROM api_projects WHERE id=? AND active=1", (project["id"],)).fetchone()
            if row is None:
                raise HTTPException(401, "API key revoked")
            cx.execute("INSERT OR IGNORE INTO api_daily VALUES(?,?,0,0)", (row["id"], day))
            attempts, reserved = cx.execute("SELECT attempts,reserved_units FROM api_daily WHERE project_id=? AND day=?",
                                             (row["id"], day)).fetchone()
            if attempts >= row["daily_requests"] or reserved + row["request_reserve_units"] > row["daily_budget_units"]:
                raise HTTPException(429, "Project daily quota exceeded")
            # Fail closed: expiry alone cannot prove a worker has stopped. A
            # crashed worker's stale lease needs explicit local admin recovery.
            active = cx.execute("SELECT count(*) FROM api_requests WHERE project_id=? AND status='running'",
                                (row["id"],)).fetchone()[0]
            if active >= row["max_concurrency"]:
                raise HTTPException(429, "Project concurrency quota exceeded", headers={"Retry-After": "5"})
            cx.execute("UPDATE api_daily SET attempts=attempts+1,reserved_units=reserved_units+? WHERE project_id=? AND day=?",
                       (row["request_reserve_units"], row["id"], day))
            cx.execute("INSERT INTO api_requests VALUES(?,?,?,?,?,?,NULL,'running')",
                       (request_id, row["id"], day, hashlib.sha256(question.encode()).hexdigest(), instant.isoformat(), stamp + 600))
            cx.commit()
        return request_id
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Project quota store unavailable") from None


def finish(request_id, status):
    # Reservation survives failures: this is an operator-defined API quota,
    # not a claim about actual provider billing.
    with connection() as cx:
        cx.execute("UPDATE api_requests SET status=?,finished_at=? WHERE id=? AND status='running'",
                   (status, now().isoformat(), request_id))
        cx.commit()


def renew(request_id):
    with connection() as cx:
        cx.execute("UPDATE api_requests SET expires_at=? WHERE id=? AND status='running'",
                   (now().timestamp() + 600, request_id))
        cx.commit()


@contextmanager
def keep_alive(request_id):
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(30):
            try:
                renew(request_id)
            except (OSError, sqlite3.Error, ValueError):
                # The concurrency guard counts running rows even after expiry.
                pass
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def release_stale(request_id):
    with connection() as cx:
        changed = cx.execute("UPDATE api_requests SET status='abandoned',finished_at=? "
                             "WHERE id=? AND status='running' AND expires_at<?",
                             (now().isoformat(), request_id, now().timestamp())).rowcount
        cx.commit()
        return bool(changed)
