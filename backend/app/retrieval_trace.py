"""Opt-in bounded local diagnostics. No HTTP exposure or changes to retrieval."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit, parse_qsl
from uuid import uuid4

from . import config

_DATA_ROOT = Path(__file__).resolve().parents[2] / "data"
_CURRENT = ContextVar("vetai_retrieval_trace", default=None)
_MAX_EVENTS, _MAX_BYTES, _MAX_FILES = 256, 1_000_000, 1000
log = logging.getLogger("vetai.trace")
_URL = re.compile(r'https?://[^\s<>"\']+', re.I)
_SECRET = re.compile(r"sk-[A-Za-z0-9_-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|Bearer\s+\S+", re.I)


def _redact(text):
    for name in ("LLM_API_KEY", "RERANK_API_KEY", "EMBEDDING_API_KEY", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        value = getattr(config, name, None)
        if isinstance(value, str) and len(value) >= 6:
            text = text.replace(value, "[redacted]")
    text = _SECRET.sub("[redacted]", text)

    def safe_url(match):
        try:
            url = urlsplit(match[0])
            keys = {k.lower() for k, _ in parse_qsl(url.query)}
            sensitive = {"signature", "sig", "token", "access_token", "api_key", "key", "awsaccesskeyid"}
            if url.username or url.password or keys & sensitive or any(k.startswith(("x-amz-", "x-goog-")) for k in keys):
                return "[redacted-url]"
        except ValueError:
            return "[redacted-url]"
        return match[0]
    return _URL.sub(safe_url, text)


def _safe(value, redacted, depth=0):
    if depth > 8:
        return "[depth-limit]"
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        clean = _redact(value)
        if clean != value:
            redacted.append(True)
        return clean[:2400]
    if isinstance(value, (tuple, list)):
        return [_safe(v, redacted, depth+1) for v in value[:256]]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:256]:
            if not isinstance(key, str):
                continue
            if any(s in key.lower() for s in ("api_key", "secret", "authorization", "password")):
                result[key[:80]] = "[redacted]"
                redacted.append(True)
            else:
                result[key[:80]] = _safe(item, redacted, depth+1)
        return result
    return "[unsupported]"


def active():
    return _CURRENT.get() is not None


def record(stage, **data):
    current = _CURRENT.get()
    if current is None:
        return
    try:
        if len(current["events"]) >= _MAX_EVENTS:
            current["dropped_events"] += 1
            return
        redacted = []
        event = _safe({"stage": stage, **data}, redacted)
        current["redacted"] |= bool(redacted)
        current["events"].append(event)
    except Exception:
        current["dropped_events"] += 1


def hit_ids(hits):
    return [{"source_id": h.source_id, "page_index": h.page_index,
             "retrieval_method": h.retrieval_method, "precise": h.precise,
             "score": h.score, "cosine_score": h.cosine_score,
             "rerank_score": h.rerank_score} for h in hits]


@contextmanager
def _directory_lock(directory):
    # mkdir is atomic across server processes. A crashed owner is not silently
    # evicted: an operator removes its stale lock after confirming it stopped.
    lock = directory / ".write-lock"
    deadline = time.monotonic() + 0.5
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError("trace lock unavailable")
            time.sleep(0.005)
    try:
        yield
    finally:
        lock.rmdir()


def _write(current):
    # Fixed private directory: callers cannot choose a path through HTTP/query.
    directory = _DATA_ROOT / "retrieval-traces"
    if directory.is_symlink():
        raise ValueError("trace directory alias")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.resolve().parent != _DATA_ROOT.resolve():
        raise ValueError("trace directory escaped data root")
    payload = json.dumps(current, ensure_ascii=False, allow_nan=False).encode("utf-8")
    while len(payload) > _MAX_BYTES and current["events"]:
        current["events"].pop()
        current["dropped_events"] += 1
        payload = json.dumps(current, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(payload) > _MAX_BYTES:
        raise ValueError("trace byte limit")
    with _directory_lock(directory):
        if sum(1 for _ in directory.glob("*.json")) >= _MAX_FILES:
            raise ValueError("trace file limit")
        target = directory / (current["trace_id"] + ".json")
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)


@contextmanager
def capture(question, mode):
    enabled = getattr(config, "RETRIEVAL_TRACE_ENABLED", False) is True
    current = ({"schema_version": 1, "trace_id": uuid4().hex,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "query_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
                "mode": mode, "events": [], "dropped_events": 0, "redacted": False}
               if enabled else None)
    token = _CURRENT.set(current)
    try:
        yield
        if current is not None:
            current["status"] = "complete"
    except BaseException as exc:
        if current is not None:
            current["status"] = "error"
            current["error_type"] = type(exc).__name__[:80]
        raise
    finally:
        _CURRENT.reset(token)
        if current is not None:
            current["finished_at"] = datetime.now(timezone.utc).isoformat()
            try:
                _write(current)
            except Exception:
                log.warning("retrieval_trace_write_failed")
