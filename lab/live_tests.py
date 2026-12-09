"""Behaviour that only a real cluster can prove. Run after lab/up.sh:  python lab/live_tests.py"""
from __future__ import annotations

import json
import subprocess
import sys
import time

from bench import KC, ROOT, kubectl, manifest

FAULT = ({"BASE_MB": "70"}, "64Mi")
results: list[tuple[bool, str, str]] = []


def ok(cond: bool, what: str, detail: str = "") -> None:
    results.append((bool(cond), what, detail))
    print("ok   " if cond else "FAIL ", what, detail, flush=True)


def helm(*sets: str) -> None:
    a = ["helm", "--kubeconfig", KC, "upgrade", "--install", "nightvigil", str(ROOT.parent / "charts/nightvigil"), "-n",
         "nightvigil", "--create-namespace", "--wait", "--timeout", "150s", "--set", "namespaces={shop}",
         "--set", "images.controller=nightvigil-controller:dev", "--set", "images.detector=nightvigil-detector:dev",
         "--set", "images.pullPolicy=Never", "--set-string", "extraEnv.NV_GLOBAL_HOUR=1000"]
    for s in sets:
        a += ["--set", s]
    r = subprocess.run(a, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr)
    kubectl("-n", "nightvigil", "rollout", "status", "deploy/nightvigil-controller", "--timeout=90s")


def agent(*args: str) -> str:
    return kubectl("-n", "nightvigil", "exec", "deploy/nightvigil-controller", "--", "nightvigil", *args, check=False)


def incidents(name: str) -> list[dict]:
    code = ("import os,urllib.request as u;print(u.urlopen(u.Request('http://localhost:8080/v1/incidents?limit=500',"
            "headers={'Authorization':'Bearer '+os.environ['NV_ADMIN_TOKEN']})).read().decode())")
    out = kubectl("-n", "nightvigil", "exec", "deploy/nightvigil-controller", "--", "python", "-c", code, check=False)
    try:
        return [i for i in json.loads(out) if i["dep"] == name]
    except ValueError:
        return []


def wait(name: str, statuses: set[str], timeout: float = 150) -> dict | None:
    end = time.time() + timeout
    while time.time() < end:
        for i in incidents(name):
            if i["status"] in statuses:
                return i
        time.sleep(1)
    return None


def deploy(name: str) -> str:
    kubectl("-n", "shop", "apply", "-f", "-", stdin=json.dumps(
        {"apiVersion": "v1", "kind": "List", "items": manifest(name, *FAULT, True)}))
    return name


def generation(name: str) -> int:
    return int(kubectl("-n", "shop", "get", "deploy", name, "-o", "jsonpath={.metadata.generation}"))


def limit(name: str) -> str:
    return kubectl("-n", "shop", "get", "deploy", name, "-o",
                   "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}")


def switch(paused: str) -> None:
    kubectl("-n", "nightvigil", "patch", "cm", "nightvigil-control", "-p", json.dumps({"data": {"paused": paused}}))


def main() -> None:
    kubectl("-n", "shop", "delete", "deploy,svc", "-l", "bench=1", check=False)
    kubectl("-n", "shop", "delete", "pod", "prober", "--ignore-not-found", "--now", check=False)
    tag = str(int(time.time()))[-5:]

    helm("mode=observe")
    sa = "--as=system:serviceaccount:nightvigil:nightvigil-controller"
    can = subprocess.run(["kubectl", "--kubeconfig", KC, "-n", "shop", "auth", "can-i", "patch", "deployments", sa],
                         capture_output=True, text=True).stdout.strip()
    ok(can == "no", "watch-only: Kubernetes refuses it permission to change anything", f"(can-i patch: {can})")
    n = deploy(f"observe-{tag}")
    i = wait(n, {"observed"})
    ok(i and generation(n) == 1 and not i["acted"], "watch-only: records what it would do and changes nothing",
       i["detail"] if i else "no incident")

    helm("mode=approve")
    n = deploy(f"approve-{tag}")
    i = wait(n, {"awaiting_approval"})
    time.sleep(5)
    ok(i and generation(n) == 1, "approve: waits for a person")
    if i:
        agent("approve", i["id"])
        j = wait(n, {"resolved", "failed", "unknown", "rolled_back", "denied"}, 240)
        ok(j and j["status"] == "resolved" and limit(n) == "128Mi", "approve: acts once approved",
           j["detail"] if j else "")

    helm("mode=auto", "autoMemory=true", "paused=true")
    n = deploy(f"paused-{tag}")
    i = wait(n, {"denied"})
    ok(i and generation(n) == 1 and "kill switch" in i["detail"], "off switch on: no change")
    kubectl("-n", "nightvigil", "delete", "cm", "nightvigil-control")
    time.sleep(62)
    ok(generation(n) == 1, "off switch missing: still no change")
    kubectl("-n", "nightvigil", "create", "cm", "nightvigil-control", "--from-literal=paused=false")
    i = wait(n, {"executing", "verifying", "resolved"}, 150)
    ok(i is not None, "off switch released: acts again", i["status"] if i else "")
    if i:
        switch("true")
        n2 = deploy(f"paused2-{tag}")
        wait(n2, {"denied"})
        ok(generation(n2) == 1, "off switch works while another fix is being checked")
    kubectl("-n", "nightvigil", "delete", "cm", "nightvigil-control")  # give it back to helm
    helm("mode=auto", "autoMemory=true", "paused=false")

    n = deploy(f"crash-{tag}")
    i = wait(n, {"executing", "verifying"})
    g = generation(n)
    kubectl("-n", "nightvigil", "delete", "pod", "-l", "app=nightvigil-controller", "--grace-period=0", "--force")
    kubectl("-n", "nightvigil", "rollout", "status", "deploy/nightvigil-controller", "--timeout=90s")
    j = wait(n, {"unknown"}, 60)
    time.sleep(75)
    ok(i and j and generation(n) == g, "killed mid-action: says 'unknown' and never repeats the change",
       f"(writes before and after: {g - 1} and {generation(n) - 1})")
    ok('"intact": true' in agent("verify-audit").replace("'", '"').replace("True", "true"),
       "audit log intact after the crash")

    probe = ("import urllib.request as u\ntry:\n print(u.urlopen('http://nightvigil-controller.nightvigil:8080/healthz',"
             "timeout=4).status)\nexcept Exception as e: print('blocked', type(e).__name__)")
    out = kubectl("-n", "shop", "run", f"probe-{tag}", "--image=nv-lab-app:dev", "--image-pull-policy=Never",
                  "--restart=Never", "--rm", "-i", "--quiet", "--command", "--", "python", "-c", probe, check=False)
    ok("blocked" in out, "other pods cannot reach the controller", out.strip()[-40:])

    kubectl("-n", "nightvigil", "scale", "deploy/nightvigil-controller", "--replicas=0")
    n = deploy(f"down-{tag}")
    time.sleep(40)
    ok(generation(n) == 1, "controller down: nothing changes")
    kubectl("-n", "nightvigil", "scale", "deploy/nightvigil-controller", "--replicas=1")
    i = wait(n, {"resolved"}, 260)
    ok(i is not None, "controller back: picks the problem up again", i["detail"] if i else "")

    bad = [w for good, w, _ in results if not good]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
