"""Read-only check of a namespace: who is being OOM-killed, who is close, and what the agent would suggest.

Uses your own kubeconfig, installs nothing, sends nothing anywhere. It only calls get and list.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .models import MI, Container, Snapshot, Target, parse_bytes, to_mi
from .policy import cap_for


@dataclass
class Finding:
    target: Target
    container: str
    limit: str | None
    percent: float | None
    restarts: int
    oom_pods: int
    problem: str
    suggestion: str


def _more(s: Settings, snap: Snapshot, c: Container) -> str:
    try:
        cur, cap = c.limit_bytes, cap_for(s, snap)
    except ValueError:
        return "check the memory limit; it could not be read"
    if cur is None:
        return "set a memory limit"
    new = min(int(cur * s.max_factor), cap) // MI * MI
    return f"raise the limit to {to_mi(new)}" if new > cur else f"already at the {to_mi(cap)} cap; a person should look"


def judge(s: Settings, snap: Snapshot, c: Container, restarts: int, oom: int, backoff: bool) -> Finding | None:
    pct = snap.percent.get(c.name)
    problem = suggestion = ""
    if oom:
        problem, suggestion = f"OOM-killed in {oom} pod(s)", _more(s, snap, c)
    elif backoff:
        problem = "crash loop, not memory"
        suggestion = "a person should read the logs of the previous run; more memory will not help"
    elif pct is not None and pct >= s.threshold:
        problem = f"at {pct:.0f}% of its limit"
        suggestion = "a restart may help for a while; if it keeps climbing, " + _more(s, snap, c)
    elif c.limit is None:
        problem, suggestion = "no memory limit", "one leak can take the whole node down; set a limit"
    return Finding(snap.target, c.name, c.limit, pct, restarts, oom, problem, suggestion) if problem else None


def scan(cluster, s: Settings, namespaces: list[str]) -> tuple[int, list[Finding], list[str]]:
    """(deployments looked at, findings, notes about anything that could not be read)"""
    seen, out, notes, measured, running = 0, [], [], False, False
    for ns in namespaces:
        for d in cluster.apps.list_namespaced_deployment(ns, _request_timeout=30).items:
            t = Target(namespace=ns, deployment=d.metadata.name)
            try:
                snap = cluster.snapshot(t)
                pods = cluster._pods(t, d)
            except ValueError as e:
                notes.append(f"{t}: skipped, {e}")
                continue
            seen += 1
            for c in snap.containers:
                st = [x for p in pods for x in (p.status.container_statuses or []) if x.name == c.name]
                last = [x.last_state.terminated or x.state.terminated for x in st]
                f = judge(s, snap, c, sum(x.restart_count for x in st),
                          sum(1 for x in last if x and x.reason == "OOMKilled"),
                          any(x.state.waiting and x.state.waiting.reason == "CrashLoopBackOff" for x in st))
                if f:
                    out.append(f)
            measured, running = measured or bool(snap.percent), running or bool(snap.available)
    if running and not measured:
        notes.append("no memory metrics at all: is metrics-server installed? OOM kills are still reported")
    out.sort(key=lambda f: (-f.oom_pods, -(f.percent or 0)))
    return seen, out, notes


def total(findings: list[Finding], seen: int) -> dict:
    """Safe to paste in public: counts only."""
    return {"deployments": seen, "findings": len(findings), "oom_killed": sum(1 for f in findings if f.oom_pods),
            "near_limit": sum("% of its limit" in f.problem for f in findings),
            "crash_loop": sum("crash loop" in f.problem for f in findings),
            "no_limit": sum(f.problem == "no memory limit" for f in findings)}


def run(namespaces: list[str], threshold: float, cap: str) -> None:
    from .k8s import KubeCluster

    s = Settings(namespaces=["read-only"], alert_secret="unused-in-scan-mode", admin_token="unused-in-scan-mode",
                 threshold=threshold, memory_cap=parse_bytes(cap))
    from kubernetes.client import ApiException

    try:
        seen, found, notes = scan(KubeCluster("unused"), s, namespaces)
    except ApiException as e:
        raise SystemExit(f"nightvigil: the cluster said {e.status} {e.reason}; scan needs get/list on deployments "
                         "and pods") from None
    except Exception as e:
        raise SystemExit(f"nightvigil: cannot reach the cluster ({type(e).__name__}); check your kubeconfig") from None
    for f in found:
        pct = "-" if f.percent is None else f"{f.percent:.0f}%"
        print(f"{f.target} / {f.container}\n    {f.problem}  (limit {f.limit or 'none'}, now {pct}, "
              f"{f.restarts} restarts)\n    {f.suggestion}")
    for n in notes:
        print("note:", n)
    print("\ncounts you can share:", total(found, seen))
