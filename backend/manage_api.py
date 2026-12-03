"""Local-only project administration. API keys are written once to a new file."""
import argparse
import json
import os
from pathlib import Path
from app import api_access


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--output-file", required=True, help="New private *.local file; never commit")
    create.add_argument("--daily-requests", type=int, default=100)
    create.add_argument("--daily-budget-rub", type=float, default=20)
    create.add_argument("--request-reserve-rub", type=float, default=1)
    create.add_argument("--max-concurrency", type=int, default=2)
    commands.add_parser("list")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("project_id")
    usage = commands.add_parser("usage")
    usage.add_argument("project_id")
    release = commands.add_parser("release-stale")
    release.add_argument("request_id")
    release.add_argument("--confirm-worker-stopped", action="store_true", required=True)
    requests = commands.add_parser("requests")
    requests.add_argument("project_id")
    args = parser.parse_args()
    if args.command == "create":
        target = Path(args.output_file).resolve()
        if target.suffix != ".local":
            parser.error("Use a private .local file (ignored by Git)")
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            project_id, key = api_access.create_project(args.name, args.daily_requests, args.daily_budget_rub,
                                                        args.request_reserve_rub, args.max_concurrency)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                descriptor = None
                output.write(key + "\n")
            print(json.dumps({"project_id": project_id, "key_file": str(target)}, ensure_ascii=False))
        except Exception:
            if descriptor is not None:
                os.close(descriptor)
            raise
    elif args.command == "list":
        api_access.init_schema()
        with api_access.connection() as cx:
            rows = cx.execute("SELECT id,name,active,daily_requests,daily_budget_units,request_reserve_units,max_concurrency FROM api_projects").fetchall()
            print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
    elif args.command == "revoke":
        print(json.dumps({"revoked": api_access.revoke(args.project_id)}))
    elif args.command == "release-stale":
        print(json.dumps({"released": api_access.release_stale(args.request_id)}))
    elif args.command == "requests":
        with api_access.connection() as cx:
            rows = cx.execute("SELECT id,started_at,finished_at,status,expires_at FROM api_requests "
                              "WHERE project_id=? ORDER BY started_at DESC LIMIT 50", (args.project_id,)).fetchall()
            print(json.dumps([dict(r) for r in rows], indent=2))
    else:
        with api_access.connection() as cx:
            daily = cx.execute("SELECT day,attempts,reserved_units FROM api_daily WHERE project_id=? ORDER BY day DESC LIMIT 30",
                               (args.project_id,)).fetchall()
            print(json.dumps([dict(r) for r in daily], indent=2))


if __name__ == "__main__":
    main()
