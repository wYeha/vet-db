import copy
import importlib.util
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app import evaluation
from app.main import app


def example():
    return dict(id="test-run", created_at="2026-12-01T00:00:00Z", mode="hybrid",
                rubric_version=evaluation.RUBRIC_VERSION, corpus={},
                cases=[dict(id=f"q{i}", query="question", category="fixed", expectation="text", answerable=True,
                            status="ok", latency_ms=10, usage={}, hits=[], evidence=[], grade=None) for i in range(12)])


def test_awaiting_and_completed_statistics(tmp_path):
    run = example()
    evaluation.save(run, tmp_path)
    assert run["status"] == "awaiting_grades"
    assert run["summary"]["mean_score"] is None
    for c in run["cases"]:
        c["grade"] = dict(score=0, reason="No result", hit_scores=[])
    evaluation.save(run, tmp_path)
    actual = evaluation.read(run["id"], tmp_path)
    assert actual["status"] == "completed"
    assert actual["summary"] == dict(total=12, graded=12, mean_score=0, weak_count=12,
                                     errors=0, average_latency_ms=10, degraded_count=0,
                                     tokens_prompt=0, tokens_completion=0)


@pytest.mark.parametrize("value", [True, -1, 101, float("nan"), float("inf")])
def test_invalid_scores(value):
    run = example()
    run["cases"][0]["grade"] = dict(score=value, reason="reason", hit_scores=[])
    with pytest.raises(ValueError):
        evaluation.validate(run)


def test_weighted_score_and_rank_validation():
    run = example()
    c = run["cases"][0]
    c["hits"] = [{}, {}, {}]
    c["grade"] = dict(score=73, reason="weighted", hit_scores=[dict(rank=i+1, score=s, reason="text") for i,s in enumerate([90,40,60])])
    # 54 + 10 + 9 = 73
    evaluation.validate(run)
    c["grade"]["score"] = 74
    with pytest.raises(ValueError): evaluation.validate(run)
    c["grade"]["score"] = 73
    c["grade"]["hit_scores"].pop()
    with pytest.raises(ValueError): evaluation.validate(run)


def test_outside_corpus_and_errors_not_in_mean(tmp_path):
    run = example()
    for c in run["cases"]:
        c.update(status="error", grade=None)
    c = run["cases"][0]
    c.update(status="ok", answerable=False, grade=dict(score=100, reason="No irrelevant hits", hit_scores=[]))
    evaluation.save(run, tmp_path)
    assert run["summary"]["graded"] == 1
    assert run["summary"]["mean_score"] == 100
    assert run["summary"]["errors"] == 11
    run["cases"][1]["grade"] = dict(score=0, reason="error", hit_scores=[])
    with pytest.raises(ValueError): evaluation.validate(run)


def test_failed_run_has_no_quality_score(tmp_path):
    run = example()
    for c in run["cases"]:
        c["status"] = "error"
    evaluation.save(run, tmp_path)
    assert run["status"] == "failed"
    assert run["summary"]["mean_score"] is None
    assert run["summary"]["graded"] == 0


def test_api_is_readonly_and_paths_restricted(tmp_path, monkeypatch):
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path))
    run = example()
    evaluation.save(run)
    (tmp_path / "broken.json").write_text("{}")
    client = TestClient(app)
    assert len(client.get("/api/evaluations").json()) == 1
    assert client.get("/api/evaluations/test-run").json()["summary"]["graded"] == 0
    assert client.get("/api/evaluations/missing").status_code == 404
    assert client.post("/api/evaluations", json=run).status_code == 405
    with pytest.raises(ValueError): evaluation.read("../index")


def runner():
    path = Path(__file__).resolve().parents[2] / "testing/hybrid/run.py"
    spec = importlib.util.spec_from_file_location("hybrid_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collector_hybrid_top_three_evidence_and_budget_stop(tmp_path, monkeypatch):
    from types import SimpleNamespace
    module = runner()
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(module, "metadata", lambda: {})
    manifest = tmp_path / "questions.json"
    manifest.write_text(json.dumps([{k:c[k] for k in ("id", "query", "category", "expectation", "answerable")} for c in example()["cases"]]))
    calls = []
    def request(base, path, payload=None):
        calls.append((path,payload))
        if path == "/api/chat":
            assert payload["mode"] == "hybrid" and payload["history"] == []
            if sum(p=="/api/chat" for p,_ in calls) == 2:
                raise module.urllib.error.HTTPError(base,429,"limit",{},None)
            return dict(hits=[dict(source_id=1,page_index=i) for i in range(5)], usage={})
        return {"markdown":"source text"}
    monkeypatch.setattr(module,"request",request)
    module.collect(SimpleNamespace(base_url="http://127.0.0.1:8011",resume=None,questions=str(manifest),requester="test"))
    paths = list((tmp_path / "runs").glob("*.json"))
    run = evaluation.read(paths[0].stem)
    assert len(run["cases"][0]["hits"]) == len(run["cases"][0]["evidence"]) == 3
    assert run["cases"][1]["status"] == "error"
    assert all(c["status"]=="skipped" for c in run["cases"][2:])
    assert len(calls) == 5


@pytest.mark.parametrize("corruption", ["root", "usage", "reason"])
def test_corrupt_artifact_does_not_break_list(tmp_path, monkeypatch, corruption):
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path))
    run = example()
    if corruption == "root":
        run = []
    elif corruption == "usage":
        run["cases"][0]["usage"] = None
    else:
        run["cases"][0]["grade"] = dict(score=0, reason=[], hit_scores=[])
    (tmp_path / "broken.json").write_text(json.dumps(run))
    client = TestClient(app)
    assert client.get("/api/evaluations").json() == []
    assert client.get("/api/evaluations/broken").status_code == 422


def test_cannot_publish_grades_before_collection_finishes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path))
    run = example()
    run["cases"][-1]["status"] = "pending"
    evaluation.save(run)
    with pytest.raises(ValueError, match="Finish collection"):
        runner().finalize(SimpleNamespace(run=run["id"], grades="not-read.json"))
    assert not evaluation.read(run["id"]).get("evaluator")


def test_null_date_does_not_break_other_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path))
    run = example()
    evaluation.save(run)
    broken = copy.deepcopy(run)
    broken.update(id="broken", created_at=None)
    (tmp_path / "broken.json").write_text(json.dumps(broken))
    client = TestClient(app)
    response = client.get("/api/evaluations")
    assert response.status_code == 200
    assert [r["id"] for r in response.json()] == [run["id"]]
    assert client.get("/api/evaluations/broken").status_code == 422


def test_interrupt_keeps_missing_evidence_explicit(tmp_path, monkeypatch):
    from types import SimpleNamespace
    module = runner()
    monkeypatch.setenv("HYBRID_EVALUATION_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(module, "metadata", lambda: {})
    manifest = tmp_path / "questions.json"
    manifest.write_text(json.dumps([{k:c[k] for k in ("id", "query", "category", "expectation", "answerable")} for c in example()["cases"]]))
    def request(base, path, payload=None):
        if path == "/api/chat":
            return dict(hits=[dict(source_id=1,page_index=0)], usage={})
        raise KeyboardInterrupt()
    monkeypatch.setattr(module,"request",request)
    with pytest.raises(KeyboardInterrupt):
        module.collect(SimpleNamespace(base_url="http://127.0.0.1:8011",resume=None,questions=str(manifest),requester="test"))
    path = next((tmp_path / "runs").glob("*.json"))
    run = evaluation.read(path.stem)
    assert run["cases"][0]["status"] == "ok"
    assert run["cases"][0]["evidence"][0]["error"] == "linked_page_not_loaded"
