#!/usr/bin/env python3
"""Authenticated VetAI v1 CLI. Keys come from env/private file, never arguments."""
import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError, URLError


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout):
    # Never forward a project credential to a redirect target.
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def main(argv=None):
    parser=argparse.ArgumentParser(prog="vetdb",description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    search=sub.add_parser("search",help="full hybrid retrieval")
    search.add_argument("query");search.add_argument("--limit",type=int,default=5)
    sources=sub.add_parser("sources")
    sources.add_argument("--limit",type=int,default=20);sources.add_argument("--offset",type=int,default=0)
    for name in ("source","toc"):
        command=sub.add_parser(name);command.add_argument("id",type=int)
    page=sub.add_parser("page");page.add_argument("id",type=int);page.add_argument("index",type=int)
    args=parser.parse_args(argv)
    base=os.environ.get("VETDB_API_BASE","http://127.0.0.1:8012").rstrip("/")
    url=urlsplit(base)
    if url.scheme not in ("http","https") or not url.hostname or url.username or url.query or url.fragment:
        parser.error("Invalid VETDB_API_BASE")
    key=os.environ.get("VETDB_API_KEY","")
    if not key and os.environ.get("VETDB_API_KEY_FILE"):
        key=Path(os.environ["VETDB_API_KEY_FILE"]).read_text(encoding="utf-8").strip()
    if not key:parser.error("Set VETDB_API_KEY or VETDB_API_KEY_FILE")
    if any(ord(char)<33 or ord(char)>126 for char in key):
        parser.error("Invalid API key format")
    payload=None
    if args.command=="search":
        path="/api/v1/retrieve";payload={"query":args.query,"limit":args.limit}
    elif args.command=="sources":
        path="/api/v1/sources?"+urlencode({"limit":args.limit,"offset":args.offset})
    elif args.command=="source":path=f"/api/v1/sources/{args.id}"
    elif args.command=="toc":path=f"/api/v1/sources/{args.id}/toc"
    else:path=f"/api/v1/sources/{args.id}/pages/{args.index}"
    request=Request(base+path,data=None if payload is None else json.dumps(payload,ensure_ascii=False).encode(),
                    headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"})
    try:
        with urlopen(request,timeout=180) as response:data=json.load(response)
    except HTTPError as exc:
        parser.exit(1,f"VetAI HTTP {exc.code}\n")
    except (URLError,TimeoutError):parser.exit(1,"VetAI connection failed\n")
    json.dump(data,sys.stdout,ensure_ascii=False,indent=2);sys.stdout.write("\n")


if __name__=="__main__":main()
