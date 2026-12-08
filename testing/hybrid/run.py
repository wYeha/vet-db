"""Capture real hybrid results, then publish an independent subagent's grades."""
import argparse
import datetime
import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app import evaluation


def request(base, path, payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as response:
        return json.load(response)


def metadata():
    from app import config, vectors
    with vectors.readonly(config.DB_PATH) as db:
        fingerprint = vectors.index_fingerprint(db)
    try:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "unknown", True
    code = hashlib.sha256()
    for relative in ("backend/app/routers/chat.py", "backend/app/vector_refinement.py", "backend/app/search_intent.py", "backend/app/ontology.py", "backend/app/relevance.py", "backend/app/query_focus.py", "backend/app/reranking.py", "backend/app/retrieval_trace.py"):
        path = ROOT / relative
        if path.exists():
            code.update(relative.encode() + b"\0" + path.read_bytes())
    return {"index_fingerprint": fingerprint, "git_revision": revision, "working_tree_dirty": dirty,
            "retrieval_code_sha256": code.hexdigest(),
            "trace_enabled": config.RETRIEVAL_TRACE_ENABLED,
            "keyword_model": config.LLM_MODEL, "embedding_model": config.EMBEDDING_MODEL,
            "rerank_enabled": config.RERANK_ENABLED, "rerank_model": config.RERANK_MODEL,
            "rerank_min_score": config.RERANK_MIN_SCORE,
            "rerank_budget_rub": config.RERANK_DAILY_BUDGET_RUB,
            "rerank_rate_rub_per_1k": config.RERANK_RUB_PER_1K_TOKENS,
            "rerank_daily_request_limit": config.RERANK_DAILY_REQUEST_LIMIT,
            "embedding_budget_rub": config.EMBEDDING_DAILY_BUDGET_RUB,
            "embedding_rate_rub_per_1k": config.EMBEDDING_RUB_PER_1K_TOKENS,
            "embedding_daily_request_limit": config.EMBEDDING_DAILY_REQUEST_LIMIT,
            "configuration_origin": "local environment; live HTTP endpoint is target",
            "embedding_usage": "not exposed by chat API; not included in token totals"}


def collect(args):
    base = args.base_url.rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.username or parsed.query or parsed.fragment or parsed.path:
        raise ValueError("Use a local VetAI HTTP base URL without credentials or path")
    if args.resume:
        run = evaluation.read(args.resume)
        if run.get("base_url") != base:
            raise ValueError("Resume must target the original endpoint")
    else:
        questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
        if not isinstance(questions, list) or not 10 <= len(questions) <= 15:
            raise ValueError("Provide 10–15 questions")
        for q in questions:
            if not all(isinstance(q.get(k), str) and q[k].strip() for k in ("id", "query", "category", "expectation")) or type(q.get("answerable")) is not bool:
                raise ValueError("Invalid question manifest")
        run = dict(id=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8],
                   created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(), mode="hybrid",
                   rubric_version=evaluation.RUBRIC_VERSION, base_url=base,
                   requester=args.requester, evaluator=None, corpus=metadata(),
                   questions_sha256=hashlib.sha256(json.dumps(questions, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                   cases=[dict(q, status="pending", hits=[], evidence=[], grade=None) for q in questions])
        evaluation.save(run)
    # Every question has one independent request, no context and no automatic retries.
    for case in run["cases"]:
        if case["status"] != "pending":
            continue
        # If interrupted after sending a paid request, resume must not silently retry it.
        case.update(status="error", error="request_interrupted_or_outcome_unknown")
        evaluation.save(run)
        started = time.monotonic()
        try:
            response = request(base, "/api/chat", {"message": case["query"], "mode": "hybrid", "history": []})
            case.update(status="ok", hits=response["hits"][:3], usage=response.get("usage", {}),
                        retrieval_warnings=response.get("retrieval_warnings", []),
                        conversation_id=response.get("conversation_id"))
            case.pop("error", None)
            case["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
            case["evidence"] = [dict(source_id=h.get("source_id"), page_index=h.get("page_index"),
                                     error="linked_page_not_loaded") for h in case["hits"]]
            for rank, hit in enumerate(case["hits"]):
                sid, page = hit.get("source_id"), hit.get("page_index")
                item = {"source_id": sid, "page_index": page}
                if type(sid) is int and type(page) is int:
                    try:
                        detail = request(base, f"/api/sources/{sid}/pages/{page}")
                        item["markdown"] = detail["markdown"]
                    except Exception:
                        item["error"] = "linked_page_unavailable"
                else:
                    item["error"] = "no_exact_page_link"
                case["evidence"][rank] = item
        except Exception as exc:
            # Do not save raw exceptions, response bodies, headers or signed URLs.
            code = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            case.update(status="error", error=f"HTTP {code}" if code else type(exc).__name__, grade=None,
                        latency_ms=round((time.monotonic() - started) * 1000, 1))
            if code == 429:
                for other in run["cases"]:
                    if other["status"] == "pending":
                        other.update(status="skipped", error="stopped_after_budget_limit")
        finally:
            evaluation.save(run)
        print(case["id"], case["status"], case.get("latency_ms"), flush=True)
    path = evaluation.save(run)
    print("RUN_ID=" + run["id"])
    print("ARTIFACT=" + str(path))


def finalize(args):
    run = evaluation.read(args.run)
    if any(c["status"] == "pending" for c in run["cases"]):
        raise ValueError("Finish collection before publishing grades")
    if run.get("evaluator") is not None:
        raise ValueError("Published grades are immutable; create a new run")
    grades = json.loads(Path(args.grades).read_text(encoding="utf-8"))
    if grades.get("run_id") != run["id"] or grades.get("rubric_version") != run["rubric_version"]:
        raise ValueError("Grades belong to another run or rubric")
    if not isinstance(grades.get("evaluator"), str) or not grades["evaluator"].strip():
        raise ValueError("Evaluator identity required")
    entries = grades["grades"]
    expected = {c["id"] for c in run["cases"] if c["status"] == "ok"}
    if {g["id"] for g in entries} != expected or len(entries) != len(expected):
        raise ValueError("Grade exactly the successfully retrieved questions")
    by_id = {g["id"]: g for g in entries}
    for case in run["cases"]:
        if case["id"] in by_id:
            case["grade"] = {k: v for k, v in by_id[case["id"]].items() if k != "id"}
    run["evaluator"] = grades["evaluator"]
    print(evaluation.save(run))
    print(json.dumps(run["summary"], ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("collect")
    capture.add_argument("--questions", default=str(Path(__file__).with_name("questions.json")))
    capture.add_argument("--base-url", default="http://127.0.0.1:8011")
    capture.add_argument("--resume")
    capture.add_argument("--requester", default="codex-requester")
    capture.set_defaults(func=collect)
    finish = commands.add_parser("finalize")
    finish.add_argument("--run", required=True)
    finish.add_argument("--grades", required=True)
    finish.set_defaults(func=finalize)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
