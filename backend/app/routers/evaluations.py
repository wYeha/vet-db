"""Read-only results of Codex requester/evaluator runs."""
import json
from fastapi import APIRouter, HTTPException
from .. import evaluation

router = APIRouter(prefix="/api/evaluations", tags=["evaluations"])


@router.get("")
def list_runs():
    runs = []
    for path in evaluation.run_directory().glob("*.json"):
        try:
            run = evaluation.read(path.stem)
            runs.append({k: run[k] for k in ("id", "created_at", "status", "mode")} | run["summary"])
        except (ValueError, KeyError, TypeError, OSError):
            continue
    return sorted(runs, key=lambda r: r["created_at"], reverse=True)


@router.get("/{run_id}")
def get_run(run_id: str):
    try:
        return evaluation.read(run_id)
    except FileNotFoundError:
        raise HTTPException(404, "Evaluation not found") from None
    except (ValueError, KeyError, TypeError, OSError):
        raise HTTPException(422, "Invalid evaluation artifact") from None
