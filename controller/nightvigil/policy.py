"""What may be done, decided in plain code. The agents choose; this only says no.

`check()` runs when the fixer agent has chosen, and again immediately before the cluster is written to.
It never picks a fix itself.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Settings
from .gitops import GIT, LASTING, git_target, managed_by
from .models import Action, ActionType, Decision, Snapshot, parse_bytes, repository, to_mi

ENABLED = "nightvigil.io/enabled"
MAX_MEMORY = "nightvigil.io/max-memory"
ALLOW = "nightvigil.io/allow"            # which fixes this app accepts, e.g. "restart,memory,rollback,scale"
MAX_REPLICAS = "nightvigil.io/max-replicas"  # scaling is off unless the owner sets this
MODE = "nightvigil.io/mode"              # an app can be stricter than the cluster-wide mode, never looser
DEFAULT_ALLOW = {"restart", "memory"}
FIX_NAME = {ActionType.RESTART: "restart", ActionType.SET_MEMORY: "memory",
            ActionType.ROLLBACK: "rollback", ActionType.SCALE: "scale"}
_STRICT = {"observe": 0, "approve": 1, "auto": 2}


@dataclass
class History:
    """What we did to this target before, read from stored results, never from LLM text."""
    recent_restart: bool = False  # a restart completed inside the escalation window
    actions_hour: int = 0
    global_hour: int = 0
    raises_day: int = 0
    rollbacks_day: int = 0
    scales_day: int = 0
    proposals_day: int = 0   # pull requests opened for this app


def allowed(snap: Snapshot) -> set[str]:
    """The owner's list of fixes for this app. Unknown words are ignored; missing means the safe default."""
    if ALLOW not in snap.annotations:
        return set(DEFAULT_ALLOW)
    return {w.strip() for w in snap.annotations[ALLOW].split(",")} & set(FIX_NAME.values())


def mode_for(s: Settings, snap: Snapshot) -> str:
    own = snap.annotations.get(MODE, "auto")
    return min(s.mode, own if own in _STRICT else "observe", key=_STRICT.__getitem__)


def max_replicas(snap: Snapshot) -> int | None:
    v = snap.annotations.get(MAX_REPLICAS, "")
    if not re.fullmatch(r"[0-9]{1,4}", v):  # read exactly as the admission policy reads it
        return None
    return int(v) or None


def cap_for(s: Settings, snap: Snapshot) -> int:
    cap = s.memory_cap
    if MAX_MEMORY in snap.annotations:  # an owner can lower the cap, never raise it
        cap = min(cap, parse_bytes(snap.annotations[MAX_MEMORY]))
    return cap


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
    if snap.generation > snap.observed_generation:
        no.append("the deployment controller has not caught up with the latest change yet")
    elif snap.updated < snap.replicas and action.type is not ActionType.ROLLBACK:
        no.append("another rollout is in progress")  # a stuck bad rollout is exactly what a rollback is for
    if snap.replicas == 0:
        no.append("deployment is scaled to zero")
    if snap.container(action.container or "") is None and action.type is not ActionType.ESCALATE:
        no.append(f"unknown container {action.container!r}")
    if h.actions_hour >= s.per_target_hour:
        no.append(f"limit of {s.per_target_hour} actions per hour reached for this deployment")
    if h.global_hour >= s.global_hour:
        no.append(f"global limit of {s.global_hour} actions per hour reached")

    name = FIX_NAME.get(action.type)
    if name and name not in allowed(snap):
        no.append(f"the owner has not allowed {name} for this app ({ALLOW})")
    if action.type is ActionType.RESTART and h.recent_restart:
        no.append(f"already restarted in the last {s.escalation_window_s // 60} minutes; "
                  "another restart is unlikely to help")
    if action.type is ActionType.SET_MEMORY:
        no += _check_memory(s, action, snap, h)
    elif action.type is ActionType.ROLLBACK:
        no += _check_rollback(s, action, snap, h)
    elif action.type is ActionType.SCALE:
        no += _check_scale(s, action, snap, h)
    elif action.type is ActionType.ESCALATE:
        no.append("escalation is not a cluster action")

    git = action.type in LASTING and _git(s, snap, h, no)

    if no:
        return Decision(verdict="deny", reasons=no)
    mode = mode_for(s, snap)
    if mode == "observe":
        return Decision(verdict="observe", reasons=["observe mode: recorded, not executed"])
    if git:  # the pull request is the approval: a person merges it
        return Decision(verdict="propose", reasons=["deployed from Git: the fix goes to a pull request"])
    if mode == "approve":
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


def _check_rollback(s: Settings, action: Action, snap: Snapshot, h: History) -> list[str]:
    prev, want = snap.previous, action.images or {}
    if prev is None:
        return ["there is no earlier revision to roll back to"]
    no: list[str] = []
    if not prev.image_only:
        no.append("the latest rollout changed more than images; rolling that back needs a person")
    if prev.current_age_s > s.rollback_window_s:
        no.append(f"the current revision is older than {s.rollback_window_s // 3600} h, so it is unlikely "
                  "to be what broke")
    if want != prev.images:
        no.append(f"rollback must restore exactly the images of revision {prev.number}")
    for c in snap.containers:
        new = want.get(c.name)
        if new is not None and (not c.image or repository(new) != repository(c.image)):
            no.append(f"{c.name}: a rollback may only change the tag, not the repository")
    if not any(want.get(c.name) not in (None, c.image) for c in snap.containers):
        no.append("the previous revision has the same images; a rollback would change nothing")
    if h.rollbacks_day >= s.rollbacks_per_day:
        no.append(f"already rolled back {h.rollbacks_day}x in 24 h")
    return no


def _check_scale(s: Settings, action: Action, snap: Snapshot, h: History) -> list[str]:
    top, new = max_replicas(snap), action.replicas
    no: list[str] = []
    if top is None:
        no.append(f"the owner has not set {MAX_REPLICAS}")
    if snap.autoscaled is not False:
        no.append("an autoscaler manages the replica count (or it could not be checked)")
    if new is None or new <= snap.replicas:
        no.append("replicas may only be raised")
    elif new > snap.replicas * 2:
        no.append("more than double the current replicas")
    elif top is not None and new > top:
        no.append(f"above the owner's maximum of {top} replicas")
    if h.scales_day >= s.scales_per_day:
        no.append(f"already scaled up {h.scales_day}x in 24 h")
    return no


def _git(s: Settings, snap: Snapshot, h: History, no: list[str]) -> bool:
    """Should this lasting fix go to Git instead of the cluster? Adds reasons to `no` when it cannot."""
    t, who = git_target(snap), managed_by(snap)
    if t is None and GIT in snap.annotations:
        no.append(f"{GIT} is not in the form owner/repo[@branch]:path.yaml")
        return True
    if t is None and who is None:
        return False
    if t is None:
        no.append(f"{who} manages this app, so a direct change would be undone at the next sync; "
                  f"set {GIT} to get a pull request instead")
    elif t.repo not in s.git_repos:
        no.append(f"Nightvigil may not open pull requests in {t.repo} (not in git_repos)")
    elif not s.github_token:
        no.append("no GitHub token is configured for pull requests")
    elif h.proposals_day >= 1:
        no.append("a pull request was already opened for this app in the last 24 h")
    return True
