"""Local, immutable-at-publication hybrid evaluation artifacts; no model calls."""
import json
import datetime
import math
import os
import re
from pathlib import Path

RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,90}\Z")
RUBRIC_VERSION = "hybrid-top3-v1"


def run_directory():
    return Path(os.environ.get("HYBRID_EVALUATION_DIR", str(Path(__file__).resolve().parents[2] / "data" / "hybrid-evaluation")))


def summary(run):
    cases = run["cases"]
    scores = [c["grade"]["score"] for c in cases if c.get("grade") is not None]
    latencies = [c["latency_ms"] for c in cases if isinstance(c.get("latency_ms"), (int, float))]
    return dict(total=len(cases), graded=len(scores),
                mean_score=round(sum(scores) / len(scores), 2) if scores else None,
                weak_count=sum(s < 60 for s in scores),
                errors=sum(c["status"] == "error" for c in cases),
                average_latency_ms=round(sum(latencies) / len(latencies), 1) if latencies else None,
                degraded_count=sum(bool(c.get("retrieval_warnings")) for c in cases),
                tokens_prompt=sum(c.get("usage", {}).get("tokens_prompt", 0) for c in cases),
                tokens_completion=sum(c.get("usage", {}).get("tokens_completion", 0) for c in cases))


def validate(run):
    if not isinstance(run, dict) or not isinstance(run.get("id"), str):
        raise ValueError("Run must be an object with an id")
    if not RUN_ID.fullmatch(run["id"]) or run.get("mode") != "hybrid":
        raise ValueError("Invalid run id or mode")
    if not isinstance(run.get("created_at"), str):
        raise ValueError("Creation date must be an ISO timestamp")
    datetime.datetime.fromisoformat(run["created_at"])
    cases = run.get("cases", [])
    if not isinstance(cases, list) or not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in cases):
        raise ValueError("Cases must be objects with string ids")
    if not 10 <= len(cases) <= 15 or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("A run requires 10–15 unique questions")
    for case in cases:
        hits = case.get("hits", [])
        usage = case.get("usage", {})
        latency = case.get("latency_ms")
        if latency is not None and (type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0):
            raise ValueError("Latency must be a non-negative finite number")
        if not isinstance(hits, list) or not all(isinstance(h, dict) for h in hits):
            raise ValueError("Hits must be objects")
        if not isinstance(usage, dict) or any(type(v) is not int or v < 0 for v in usage.values()):
            raise ValueError("Usage must contain non-negative integers")
        if case.get("status") not in ("pending", "ok", "error", "skipped") or len(hits) > 3:
            raise ValueError("Invalid case status/top-three results")
        grade = case.get("grade")
        if grade is None:
            continue
        if not isinstance(grade, dict):
            raise ValueError("Grade must be an object")
        if case["status"] != "ok":
            raise ValueError("Transport errors cannot be graded")
        def score(value):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError("Scores must be finite numbers from 0 to 100")
        score(grade.get("score"))
        if not isinstance(grade.get("reason"), str) or not grade["reason"].strip():
            raise ValueError("Grade needs an explanation")
        hit_scores = grade.get("hit_scores")
        if not isinstance(hit_scores, list) or not all(isinstance(h, dict) for h in hit_scores):
            raise ValueError("Hit scores must be objects")
        if [h.get("rank") for h in hit_scores] != list(range(1, len(hits) + 1)):
            raise ValueError("Grade every returned hit, in rank order")
        for item in hit_scores:
            score(item.get("score"))
            if not isinstance(item.get("reason"), str) or not item["reason"].strip():
                raise ValueError("Every hit needs an explanation")
        if case.get("answerable", True) and hit_scores:
            weights = [0.6, 0.25, 0.15][:len(hit_scores)]
            expected = round(sum(h["score"] * w for h, w in zip(hit_scores, weights)) / sum(weights), 2)
            if abs(grade["score"] - expected) > 0.011:
                raise ValueError("Overall score must equal normalized top-three weighted score")
        elif not case.get("hits") and case.get("answerable", True) and grade["score"] != 0:
            raise ValueError("An answerable empty result scores zero")
        elif not case.get("answerable", True):
            expected = 0 if case.get("hits") else 100
            if grade["score"] != expected:
                raise ValueError("Out-of-corpus test scores 100 only for empty results")
    return run


def save(run, directory=None):
    validate(run)
    run["summary"] = summary(run)
    terminal = all(c["status"] != "pending" for c in run["cases"])
    judged = all(c.get("grade") is not None for c in run["cases"] if c["status"] == "ok")
    has_errors = any(c["status"] in ("error", "skipped") for c in run["cases"])
    all_failed = all(c["status"] in ("error", "skipped") for c in run["cases"])
    run["status"] = ("failed" if all_failed else "partial" if terminal and judged and has_errors
                     else "completed" if terminal and judged else "awaiting_grades" if terminal else "running")
    directory = Path(directory) if directory is not None else run_directory()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (run["id"] + ".json")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(run, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(target)
    return target


def read(run_id, directory=None):
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid run id")
    directory = Path(directory) if directory is not None else run_directory()
    run = validate(json.loads((directory / (run_id + ".json")).read_text(encoding="utf-8")))
    if run["id"] != run_id:
        raise ValueError("Run identity mismatch")
    run["summary"] = summary(run)
    return run
