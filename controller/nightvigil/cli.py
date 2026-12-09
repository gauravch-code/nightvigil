"""nightvigil scan -n NAMESPACE   read-only check, installs nothing

nightvigil serve | incidents | show ID | approve ID | reject ID | pause | resume | verify-audit
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time

import httpx


class ApiError(RuntimeError):
    pass


def call(method: str, path: str, body: dict | None = None):
    url = os.environ.get("NV_URL", "http://localhost:8080")
    tok = os.environ.get("NV_ADMIN_TOKEN", "")
    r = httpx.request(method, url + path, json=body, headers={"Authorization": f"Bearer {tok}"}, timeout=15)
    if r.status_code >= 400:
        raise ApiError(f"{r.status_code} {r.text[:300]}")
    return r.json()


def main(argv: list[str] | None = None) -> None:
    try:
        _main(argv)
    except (ApiError, httpx.HTTPError, OSError) as e:
        sys.exit(f"nightvigil: {e}")


def _main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="nightvigil", description=__doc__)
    p.add_argument("cmd", choices=["scan", "serve", "incidents", "show", "approve", "reject", "pause", "resume",
                                   "verify-audit"])
    p.add_argument("id", nargs="?")
    p.add_argument("--why", default="")
    p.add_argument("-n", "--namespace", action="append", help="scan: namespace to look at (repeatable)")
    p.add_argument("--threshold", type=float, default=85)
    p.add_argument("--cap", default="2Gi", help="scan: never suggest more memory than this")
    a = p.parse_args(argv)
    if a.cmd in ("show", "approve", "reject") and not a.id:
        p.error("an incident id is required")
    if a.cmd == "scan":
        if not a.namespace:
            p.error("scan needs at least one -n NAMESPACE")
        from .scan import run

        run(a.namespace, a.threshold, a.cap)
        return
    if a.cmd == "serve":
        import uvicorn

        uvicorn.run("nightvigil.api:build", factory=True, host="0.0.0.0", port=8080, log_level="warning")
        return
    try:
        who = getpass.getuser()
    except Exception:  # no passwd entry inside a container
        who = "admin"
    note = {"actor": who, "why": a.why}
    if a.cmd == "incidents":
        for r in call("GET", "/v1/incidents"):
            act = (r["action"] or {}).get("type", "-")
            when = time.strftime("%m-%d %H:%M:%S", time.localtime(r["created"]))
            print(f"{r['id']}  {when}  {r['status']:18} {r['ns']}/{r['dep']:22} {r['kind']:16} {act:11} {r['detail']}")
    elif a.cmd == "show":
        print(json.dumps(call("GET", f"/v1/incidents/{a.id}"), indent=2))
    elif a.cmd in ("approve", "reject"):
        print(call("POST", f"/v1/incidents/{a.id}/{a.cmd}", note)["result"])
    elif a.cmd in ("pause", "resume"):
        print(call("POST", f"/v1/{a.cmd}", note))
    else:
        print(call("GET", "/v1/audit/verify"))


if __name__ == "__main__":
    main()
