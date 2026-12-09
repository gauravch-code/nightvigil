"""What may be done, decided in plain code.

The planner (rules or LLM) can only pick from `candidates()`. Whatever it picks must then pass
`check()`, which runs again immediately before the cluster is written to.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .models import MI, Action, ActionType, Alert, AlertKind, Decision, Snapshot, parse_bytes, to_mi

ENABLED = "nightvigil.io/enabled"
MAX_MEMORY = "nightvigil.io/max-memory"


@dataclass
class History:
    """What we did to this target before, read from stored results, never from LLM text."""
    recent_restart: bool = False  # a restart completed inside the escalation window
    actions_hour: int = 0
    global_hour: int = 0
    raises_day: int = 0


def cap_for(s: Settings, snap: Snapshot) -> int:
    cap = s.memory_cap
    if MAX_MEMORY in snap.annotations:  # an owner can lower the cap, never raise it
        cap = min(cap, parse_bytes(snap.annotations[MAX_MEMORY]))
    return cap


def next_memory(s: Settings, snap: Snapshot, container: str) -> int | None:
    c = snap.container(container)
    if c is None or c.limit_bytes is None:
        return None
    new = min(int(c.limit_bytes * s.max_factor), cap_for(s, snap)) // MI * MI
    return new if new > c.limit_bytes else None


def candidates(s: Settings, alert: Alert, snap: Snapshot, h: History) -> list[Action]:
    """Options in order of preference. ESCALATE is always available."""
    out: list[Action] = []
    if alert.kind is AlertKind.MEMORY_PRESSURE and not h.recent_restart:
        out.append(Action(type=ActionType.RESTART, container=alert.container,
                          reason="first occurrence: a rolling restart is the smallest fix"))
    if alert.kind is AlertKind.OOM_KILLED or (alert.kind is AlertKind.MEMORY_PRESSURE and h.recent_restart):
        try:
            mem = next_memory(s, snap, alert.container)
        except ValueError:
            mem = None
        if mem and h.raises_day < s.raises_per_day:
            why = ("Kubernetes already restarts OOM-killed containers, so another restart cannot help"
                   if alert.kind is AlertKind.OOM_KILLED else "the problem came back after a restart")
            out.append(Action(type=ActionType.SET_MEMORY, container=alert.container, memory_bytes=mem,
                              reason=f"{why}; raise the limit to {to_mi(mem)}"))
    out.append(Action(type=ActionType.ESCALATE, reason="no safe automatic fix; a person should look"))
    return out


def check(s: Settings, action: Action, snap: Snapshot, h: History, *, paused: bool) -> Decision:
    no: list[str] = []
    t = snap.target
    if paused:
        no.append("kill switch is on (or could not be read)")
    if t.namespace not in s.namespaces or t.namespace == s.own_namespace:
        no.append(f"namespace {t.namespace} is not managed")
    if snap.annotations.get(ENABLED) != "true":
        no.append(f"deployment has not opted in ({ENABLED}=true)")
    if snap.paused:
        no.append("deployment rollout is paused by its owner")
    if snap.generation > snap.observed_generation or snap.updated < snap.replicas:
        no.append("another rollout is in progress")
    if snap.replicas == 0:
        no.append("deployment is scaled to zero")
    if snap.container(action.container or "") is None and action.type is not ActionType.ESCALATE:
        no.append(f"unknown container {action.container!r}")
    if h.actions_hour >= s.per_target_hour:
        no.append(f"limit of {s.per_target_hour} actions per hour reached for this deployment")
    if h.global_hour >= s.global_hour:
        no.append(f"global limit of {s.global_hour} actions per hour reached")

    if action.type is ActionType.SET_MEMORY:
        no += _check_memory(s, action, snap, h)
    elif action.type is ActionType.ESCALATE:
        no.append("escalation is not a cluster action")

    if no:
        return Decision(verdict="deny", reasons=no)
    if s.mode == "observe":
        return Decision(verdict="observe", reasons=["observe mode: recorded, not executed"])
    if s.mode == "approve":
        return Decision(verdict="approve", reasons=["approve mode: a person must confirm"])
    if action.type is ActionType.SET_MEMORY and not s.auto_memory:
        return Decision(verdict="approve", reasons=["memory changes need approval"])
    return Decision(verdict="allow", reasons=["within policy"])


def _check_memory(s: Settings, action: Action, snap: Snapshot, h: History) -> list[str]:
    c, new = snap.container(action.container or ""), action.memory_bytes
    no: list[str] = []
    try:
        cur, cap = (c.limit_bytes if c else None), cap_for(s, snap)
    except ValueError as e:
        return [f"unreadable memory setting: {e}"]
    if cur is None or new is None:
        return ["container has no readable memory limit"]
    if new <= cur:
        no.append("memory may only be raised")
    if new > int(cur * s.max_factor):
        no.append(f"more than {s.max_factor:g}x the current limit")
    if new > cap:
        no.append(f"above the cap of {to_mi(cap)}")
    if h.raises_day >= s.raises_per_day:
        no.append(f"already raised {h.raises_day}x in 24 h")
    return no
