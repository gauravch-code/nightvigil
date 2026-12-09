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


def _one(x, n: int = 160) -> str:
    s = x if isinstance(x, str) else json.dumps(x, separators=(",", ":"))
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def timeline(r: dict) -> str:
    """What happened, in the order it happened, readable by a person at 3 a.m."""
    t0 = r["created"]
    out = [f"{r['id']}  {r['ns']}/{r['dep']}  {r['kind']}  ->  {r['status']}",
           f"decided by: {r.get('planner') or '-'}", ""]
    f = r.get("findings")
    if f:
        out += [f"cause ({f.get('confidence', '?')} confidence): {f.get('category')}", f"  {f.get('summary', '')}"]
        out += [f"  - {e}" for e in f.get("evidence", [])]
        if f.get("suggested_fix"):
            out.append(f"  suggested fix: {f['suggested_fix']}")
        if f.get("instructions_found"):
            out.append(f"  ignored planted instructions: {f['instructions_found']}")
        out.append("")
    for st in r.get("trace") or []:
        at = f"+{st['t'] - t0:5.0f}s  {st['agent']:<12}"
        if st["kind"] == "call":
            out.append(f"{at} -> {st['tool']}({_one(st.get('args') or {}, 90) if st.get('args') else ''})")
        elif st["kind"] == "result":
            out.append(f"{' ' * 22}   {_one(st.get('output', ''))}")
        elif st["kind"] == "thought":
            out.append(f"{at}    thinks: {_one(st.get('text', ''))}")
        elif st["kind"] == "error":
            out.append(f"{at} !! {st.get('text', '')}")
    out.append("")
    for e in r.get("audit", []):
        if e["actor"] in ("policy", "controller") or e["event"] in ("approved", "rejected"):
            data = json.loads(e["data"]) if e.get("data") else {}
            out.append(f"+{e['ts'] - t0:5.0f}s  {e['actor']:<12} {e['event']}  {_one(data, 120) if data else ''}")
    if r.get("detail"):
        out += ["", f"result: {r['detail']}"]
    return "\n".join(out)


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
    p.add_argument("--json", action="store_true", help="show: print the raw record")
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
        r = call("GET", f"/v1/incidents/{a.id}")
        print(json.dumps(r, indent=2) if a.json else timeline(r))
    elif a.cmd in ("approve", "reject"):
        print(call("POST", f"/v1/incidents/{a.id}/{a.cmd}", note)["result"])
    elif a.cmd in ("pause", "resume"):
        print(call("POST", f"/v1/{a.cmd}", note))
    else:
        print(call("GET", "/v1/audit/verify"))


if __name__ == "__main__":
    main()
