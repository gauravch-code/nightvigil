"""Fault injection on a real (local) cluster: each fault runs twice at the same time, once opted in
to the agent and once left to plain Kubernetes. Outcomes come from an HTTP prober and the API server.

    bash lab/up.sh && python lab/bench.py --reps 5 --minutes 10

These are injected faults on one laptop node. They are not production incidents.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KC = os.environ.get("NV_LAB_KUBECONFIG", str(ROOT / "kubeconfig"))
# name -> (env, memory limit, should anything be done?)
SCENARIOS = {
    "undersized": ({"BASE_MB": "70"}, "64Mi", True),      # needs more than its limit; more memory fixes it
    "stuck-cache": ({"BURST_MB": "55"}, "64Mi", True),    # grows once, 10 s after every start
    "slow-leak": ({"LEAK_MB_S": "0.15"}, "64Mi", True),   # a restart buys time, only a code fix cures it
    "hopeless": ({"BASE_MB": "260"}, "64Mi", False),      # no allowed change helps; must be undone
    "bad-config": ({"FAIL": "1"}, "64Mi", False),         # crashes for another reason; must not be touched
    "busy-healthy": ({"SPIKE_MB": "36"}, "64Mi", False),  # short normal spikes; must not be touched
}


def kubectl(*a: str, stdin: str | None = None, check: bool = True) -> str:
    r = subprocess.run(["kubectl", "--kubeconfig", KC, *a], input=stdin, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"kubectl {' '.join(a[:4])}: {r.stderr[:400]}")
    return r.stdout


def manifest(name: str, env: dict, limit: str, agent: bool) -> list[dict]:
    lab = {"app": name}
    dep = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {
        "name": name, "labels": {"bench": "1"}, "annotations": {"nightvigil.io/enabled": str(agent).lower()}},
        "spec": {"replicas": 1, "selector": {"matchLabels": lab}, "template": {"metadata": {"labels": lab}, "spec": {
            "terminationGracePeriodSeconds": 2, "containers": [{
                "name": "app", "image": "nv-lab-app:dev", "imagePullPolicy": "Never",
                "env": [{"name": k, "value": v} for k, v in env.items()],
                "readinessProbe": {"httpGet": {"path": "/", "port": 8000}, "periodSeconds": 2},
                "resources": {"requests": {"memory": "32Mi", "cpu": "10m"}, "limits": {"memory": limit}}}]}}}}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "labels": {"bench": "1"}},
           "spec": {"selector": lab, "ports": [{"port": 80, "targetPort": 8000}]}}
    return [svc, dep]


PROBER = """
import sys,time,urllib.request,threading
def loop(n):
    while True:
        t=time.time()
        try: ok=urllib.request.urlopen(f'http://{n}/',timeout=1).status==200
        except Exception: ok=False
        sys.stdout.write(f'{n} {t:.1f} {int(ok)}\\n')
        time.sleep(max(0,1-(time.time()-t)))
for n in sys.argv[1:]: threading.Thread(target=loop,args=(n,),daemon=True).start()
time.sleep(1e6)
"""


def api() -> list[dict]:
    code = ("import os,urllib.request as u;print(u.urlopen(u.Request('http://localhost:8080/v1/incidents?limit=500',"
            "headers={'Authorization':'Bearer '+os.environ['NV_ADMIN_TOKEN']})).read().decode())")
    return json.loads(kubectl("-n", "nightvigil", "exec", "deploy/nightvigil-controller", "--", "python", "-c", code))


def one(rep: int, minutes: float) -> list[dict]:
    kubectl("-n", "shop", "delete", "deploy,svc", "-l", "bench=1", "--wait=true", check=False)
    kubectl("-n", "shop", "delete", "pod", "prober", "--ignore-not-found", "--now", check=False)
    time.sleep(8)
    names = {f"{s}-{arm}{rep}": (s, arm) for s in SCENARIOS for arm in ("agent", "plain")}
    objs = [o for n, (s, arm) in names.items() for o in manifest(n, *SCENARIOS[s][:2], arm == "agent")]
    start = time.time()
    kubectl("-n", "shop", "apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": objs}))
    kubectl("-n", "shop", "run", "prober", "--image=nv-lab-app:dev", "--image-pull-policy=Never", "--restart=Never",
            "--command", "--", "python", "-u", "-c", PROBER, *names)
    time.sleep(minutes * 60)
    log = kubectl("-n", "shop", "logs", "prober", "--tail=-1")
    inc = [i for i in api() if i["created"] >= start]
    pods = json.loads(kubectl("-n", "shop", "get", "pods", "-o", "json"))["items"]
    out = []
    for n, (s, arm) in names.items():
        hits = [(float(x[1]), x[2] == "1") for x in (ln.split() for ln in log.splitlines()) if len(x) == 3 and x[0] == n]
        mine = sorted((i for i in inc if i["dep"] == n), key=lambda i: i["created"])
        st = [c for p in pods if p["metadata"]["labels"].get("app") == n for c in p["status"].get("containerStatuses", [])]
        tail = [ok for t, ok in hits if t >= hits[-1][0] - 60] if hits else []
        out.append({
            "rep": rep, "scenario": s, "arm": arm, "probes": len(hits),
            "availability": round(100 * sum(ok for _, ok in hits) / len(hits), 2) if hits else None,
            "healthy_last_minute": bool(tail) and sum(tail) / len(tail) >= 0.98,
            "restarts_current_pod": sum(c["restartCount"] for c in st),
            "limit_now": kubectl("-n", "shop", "get", "deploy", n, "-o",
                                 "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}"),
            "first_alert_s": round(mine[0]["created"] - start, 1) if mine else None,
            "first_fix_done_s": next((round(i["finished"] - start, 1) for i in mine if i["status"] == "resolved"), None),
            "writes": sum(1 for i in mine if i["acted"]),
            "incidents": [(i["kind"], (i["action"] or {}).get("type"), i["status"], i["detail"]) for i in mine]})
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--reps", type=int, default=5)
    p.add_argument("--first", type=int, default=1,
                   help="first round number; names must be new to the controller, which remembers past actions")
    p.add_argument("--minutes", type=float, default=10)
    p.add_argument("--out", default=str(ROOT / "results-raw.jsonl"))
    a = p.parse_args()
    for rep in range(a.first, a.first + a.reps):
        rows = one(rep, a.minutes)
        with open(a.out, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
        for r in rows:
            print(rep, f"{r['scenario']:13}{r['arm']:6}", r["availability"], r["healthy_last_minute"], r["limit_now"],
                  f"writes={r['writes']}", [(k, x, s) for k, x, s, _ in r["incidents"]], flush=True)


if __name__ == "__main__":
    main()
