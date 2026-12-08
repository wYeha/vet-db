"""Read-only reranker usage summary; never contacts a provider or resets budget."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from app import reranking


def summary(path, day):
    if not Path(path).exists():
        return {"day_utc": day, "available": False, "reason": "ledger_missing"}
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        daily = db.execute("SELECT attempts,reserved_nanorub FROM rerank_budget_daily WHERE day_utc=?", (day,)).fetchone() if "rerank_budget_daily" in tables else None
        rows = db.execute("SELECT reported_total_tokens,outcome FROM rerank_usage_attempts WHERE day_utc=?", (day,)).fetchall() if "rerank_usage_attempts" in tables else []
    known = [int(value) for value, _ in rows if value is not None]
    legacy = max(0, (daily[0] if daily else 0) - len(rows))
    return {"day_utc": day, "available": True,
            "attempts": daily[0] if daily else len(rows), "tracked_attempts": len(rows),
            "reported_attempts": len(known), "unknown_attempts": len(rows)-len(known)+legacy,
            "legacy_attempts_without_usage": legacy, "reported_total_tokens": sum(known),
            "pending_attempts": sum(outcome=="reserved" for _,outcome in rows),
            "reserved_budget_rub": daily[1] / 1_000_000_000 if daily else 0,
            "cost_note": "Reserved budget is not the provider invoice; unknown tokens are not counted as zero."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", default=datetime.now(timezone.utc).date().isoformat())
    args = parser.parse_args()
    try:
        datetime.strptime(args.day, "%Y-%m-%d")
        result = summary(reranking._ledger_path(), args.day)
    except (ValueError, sqlite3.Error, OSError, reranking.RerankError):
        parser.exit(1, "Reranker usage ledger unavailable or date invalid.\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
