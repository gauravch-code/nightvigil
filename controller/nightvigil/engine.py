"""Alert -> agents investigate and choose -> policy -> (approval) -> act -> measure -> maybe undo.

Outcomes come from reading the cluster, never from what an agent said it did.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from .config import Settings
from .k8s import Ambiguous, Cluster, Conflict, Refused
from .models import MEMORY_KINDS, Action, ActionType, Alert, Container, Decision, Snapshot, Status, Target, to_mi
from .policy import History, check
from .store import Store

log = logging.getLogger("nightvigil")


class Engine:
    def __init__(self, s: Settings, cluster: Cluster, store: Store, brain, *,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 workers: int = 4, notify: Callable[[str], None] | None = None, gitops=None):
        self.s, self.k, self.store = s, cluster, store
        self.notify = notify or (lambda inc: None)
        self.gitops = gitops  # opens pull requests for apps deployed from Git; None = not configured
        self.brain = brain  # anything with plan(alert, snapshot, history) -> brain.Plan
        self.clock, self.sleep = clock, sleep
        self.pool = ThreadPoolExecutor(workers) if workers else None
        self.intake, self.act = threading.Lock(), threading.Lock()

    # ---------------------------------------------------------------- intake
    def submit(self, alert: Alert) -> tuple[str, bool]:
        """Returns (incident id, is_new). Repeats of a known problem join the existing incident."""
        with self.intake:
            cur = self.store.active_or_cooling(alert.target, self.s.cooldown_s, self.s.human_cooldown_s)
            if cur:
                self.store.bump(cur["id"])
                return cur["id"], False
            inc = self.store.open(alert.target, alert.kind.value, alert.model_dump(mode="json"))
        self._run(self.decide, inc, alert)
        return inc, True

    def _run(self, fn, inc: str, *args) -> None:
        def guarded():
            try:
                fn(inc, *args)
            except Exception as e:
                log.exception("incident %s", inc)
                self._finish(inc, Status.UNKNOWN, f"internal error: {type(e).__name__}: {e}")

        if self.pool:
            self.pool.submit(guarded)
        else:
            guarded()

    # ---------------------------------------------------------------- decide
    def paused(self) -> bool:
        return self.store.flag("paused") or self.k.paused()

    def history(self, t: Target) -> History:
        now = self.clock()
        return History(
            recent_restart=self.store.count_acted(now - self.s.escalation_window_s, t, ActionType.RESTART) > 0,
            actions_hour=self.store.count_acted(now - 3600, t), global_hour=self.store.count_acted(now - 3600),
            raises_day=self.store.count_acted(now - 86400, t, ActionType.SET_MEMORY),
            rollbacks_day=self.store.count_acted(now - 86400, t, ActionType.ROLLBACK),
            scales_day=self.store.count_acted(now - 86400, t, ActionType.SCALE),
            proposals_day=self.store.count_status(now - 86400, t, Status.PROPOSED))

    def decide(self, inc: str, alert: Alert) -> None:
        snap, h = self.k.snapshot(alert.target, full=True), self.history(alert.target)
        self.store.update(inc, status=Status.INVESTIGATING)
        plan = self.brain.plan(alert, snap, h)
        self.store.update(inc, status=Status.OPEN, action=plan.action.model_dump(mode="json"), planner=plan.who,
                          detail=plan.diagnosis, before=snap.model_dump(mode="json"), findings=plan.findings,
                          trace=plan.steps)
        for st in plan.steps:  # the tamper-evident log records what each agent did, not what tools returned
            if st["kind"] in ("call", "final", "error"):
                self.store.audit(st["agent"], st["kind"], inc, {k: st[k] for k in ("tool", "args", "text") if k in st})
        self.store.audit(plan.who, "planned", inc, {"chose": plan.action.id, "reason": plan.action.reason})
        if plan.action.type is ActionType.ESCALATE:
            return self._finish(inc, Status.ESCALATED, plan.action.reason or plan.diagnosis)
        d = check(self.s, plan.action, snap, h, paused=self.paused())
        self._decided(inc, d)
        if d.verdict == "deny":
            self._finish(inc, Status.DENIED, "; ".join(d.reasons))
        elif d.verdict == "observe":
            self._finish(inc, Status.OBSERVED, f"would have done {plan.action.id}: {plan.action.reason}")
        elif d.verdict == "propose":
            self._propose(inc, plan.action, snap, plan.findings)
        elif d.verdict == "approve":
            self.store.update(inc, status=Status.AWAITING, expires=self.clock() + self.s.approval_ttl_s)
            self.notify(inc)
        elif self.store.claim(inc, Status.OPEN, Status.EXECUTING):
            self.execute(inc, approved=False)

    def _propose(self, inc: str, action: Action, snap: Snapshot, findings: dict | None) -> None:
        from .github import GitHubError
        from .gitops import NotApplicable, describe

        what = describe(action, snap)
        if self.gitops is None:
            return self._finish(inc, Status.ESCALATED, f"deployed from Git and no GitHub access is configured; "
                                                       f"suggested change: {what}. {action.reason}")
        try:
            url = self.gitops.propose(inc, action, snap, findings)
        except (NotApplicable, GitHubError) as e:
            return self._finish(inc, Status.ESCALATED, f"could not open a pull request ({e}); "
                                                       f"suggested change: {what}. {action.reason}")
        self.store.audit("controller", "pull_request", inc, {"url": url, "change": what})
        self._finish(inc, Status.PROPOSED, f"pull request opened: {url} ({what})")

    def _decided(self, inc: str, d: Decision) -> None:
        self.store.update(inc, decision=d.model_dump())
        self.store.audit("policy", d.verdict, inc, {"reasons": d.reasons})

    # ---------------------------------------------------------------- people
    def approve(self, inc: str, actor: str) -> str:
        row = self.store.get(inc)
        if not row or row["status"] != Status.AWAITING.value:
            return "not awaiting approval"
        if self.clock() > (row["expires"] or 0):
            self._finish(inc, Status.EXPIRED, "approval window passed")
            return "expired"
        if not self.store.claim(inc, Status.AWAITING, Status.EXECUTING):
            return "already handled"
        self.store.audit(actor, "approved", inc, {})
        self._run(lambda i: self.execute(i, approved=True), inc)
        return "approved"

    def reject(self, inc: str, actor: str, why: str = "") -> str:
        if not self.store.claim(inc, Status.AWAITING, Status.REJECTED):
            return "not awaiting approval"
        self.store.audit(actor, "rejected", inc, {"why": why[:300]})
        self.store.update(inc, detail=f"rejected: {why[:300]}", finished=self.clock())
        return "rejected"

    def expire(self) -> None:
        for r in self.store.list(1000, Status.AWAITING.value):
            if self.clock() > (r["expires"] or 0) and self.store.claim(r["id"], Status.AWAITING, Status.EXPIRED):
                self.store.update(r["id"], detail="approval window passed", finished=self.clock())
                self.store.audit("controller", "expired", r["id"], {})

    # ---------------------------------------------------------------- act
    def execute(self, inc: str, *, approved: bool) -> None:
        row = self.store.get(inc)
        alert, action = Alert(**row["alert"]), Action(**row["action"])
        planned = Snapshot(**row["before"])
        for _ in range(4):
            with self.act:  # one write at a time, so rate limits cannot be raced
                snap = self.k.snapshot(alert.target, full=True)
                d = check(self.s, action, snap, self.history(alert.target), paused=self.paused())
                if action.type is ActionType.SET_MEMORY and self._limit(snap, action) != self._limit(planned, action):
                    d = Decision(verdict="deny", reasons=["the memory limit changed since this was planned"])
                elif snap.generation != planned.generation:
                    d = Decision(verdict="deny", reasons=["the deployment changed since this was planned"])
                if d.verdict not in (("allow", "approve") if approved else ("allow",)):
                    self._decided(inc, d)
                    return self._finish(inc, Status.DENIED, "; ".join(d.reasons))
                self.store.update(inc, before=snap.model_dump(mode="json"), acted=self.clock())
                self.store.audit("controller", "writing", inc, {"action": action.id, "rv": snap.resource_version})
                try:
                    self._write(snap, action, inc)
                    break
                except Conflict:
                    self.store.update(inc, acted=None)  # definitely not applied; look again and re-check
                except Refused as e:
                    self.store.update(inc, acted=None)
                    return self._finish(inc, Status.FAILED, f"Kubernetes refused the change: {e}")
                except Ambiguous as e:
                    if not self._landed(alert.target, inc, action):
                        return self._finish(inc, Status.UNKNOWN, f"write outcome unclear: {e}")
                    break
            self.sleep(0.5)
        else:
            return self._finish(inc, Status.DENIED, "the deployment kept changing while we tried to act")
        self.store.update(inc, status=Status.VERIFYING)
        self.store.audit("controller", "written", inc, {"action": action.id})
        self._verify(inc, alert, action, snap)

    @staticmethod
    def _ours(snap: Snapshot, inc: str, action: Action, before: Snapshot) -> bool:
        """Is the deployment still as our change left it? Scaling leaves no stamp, so it is judged by the
        replica count and by nothing else having changed since (one generation for our write)."""
        if action.type is ActionType.SCALE:
            return (snap.replicas == action.replicas and snap.generation <= before.generation + 1
                    and snap.template_incident == before.template_incident)
        return snap.template_incident == inc

    @staticmethod
    def _limit(snap: Snapshot, action: Action) -> str | None:
        c = snap.container(action.container or "")
        return c.limit if c else None

    def _write(self, snap: Snapshot, action: Action, inc: str) -> None:
        if action.type is ActionType.RESTART:
            self.k.restart(snap, action.container, inc)
        elif action.type is ActionType.ROLLBACK:
            self.k.rollback(snap, action.images, inc)
        elif action.type is ActionType.SCALE:
            self.k.scale(snap, action.replicas, inc)
        else:
            c = snap.container(action.container)
            new = to_mi(action.memory_bytes)
            # keep Guaranteed pods Guaranteed; otherwise leave the owner's request alone
            self.k.set_memory(snap, c.name, new, new if c.request and c.request == c.limit else None, inc)

    def _landed(self, t: Target, inc: str, action: Action) -> bool:
        for _ in range(3):
            try:
                snap = self.k.snapshot(t)
                if action.type is ActionType.SCALE:
                    return snap.replicas == action.replicas
                return snap.template_incident == inc
            except Exception:
                self.sleep(2)
        return False

    # ---------------------------------------------------------------- verify
    def _verify(self, inc: str, alert: Alert, action: Action, before: Snapshot) -> None:
        ok, why, after, crashing = self._watch(inc, alert, action, before)
        if after:
            self.store.update(inc, after=after.model_dump(mode="json"))
        if ok:
            return self._finish(inc, Status.RESOLVED, why)
        if ok is None:
            return self._finish(inc, Status.UNKNOWN, why)
        if action.type is ActionType.SET_MEMORY and crashing:
            return self._undo(inc, alert.target, before.container(action.container), action, why)
        if action.type is ActionType.SCALE:  # never scaled down by us: that power would also let us shrink apps
            why += f"; left at {action.replicas} replicas (within the owner's maximum), a person should decide"
        if action.type is ActionType.ROLLBACK:
            why += "; the previous images did not help either, so this is not just a bad image"
        self._finish(inc, Status.FAILED, why)

    @staticmethod
    def _memory_matters(alert: Alert, action: Action) -> bool:
        return alert.kind in MEMORY_KINDS or action.type is ActionType.SET_MEMORY

    def _watch(self, inc: str, alert: Alert, action: Action,
               before: Snapshot) -> tuple[bool | None, str, Snapshot | None, bool]:
        """(healthy?, why, last snapshot, still crashing?). None means we could not tell."""
        snap, errors, end = None, 0, self.clock() + self.s.rollout_timeout_s
        while self.clock() < end:
            snap, errors = self._peek(alert.target, snap, errors)
            if errors > 5:
                return None, "lost contact with the cluster while verifying", snap, False
            if snap and not self._ours(snap, inc, action, before):
                return None, "someone else changed the deployment while verifying", snap, False
            if snap and errors == 0 and snap.rolled_out:
                break
            self.sleep(self.s.poll_s)
        else:
            return False, f"rollout did not finish in {self.s.rollout_timeout_s}s", snap, True

        base, pods, seen, end = snap.restarts, set(snap.pods), False, self.clock() + self.s.soak_s
        readings: list[tuple[float, float]] = []
        while self.clock() < end:
            self.sleep(self.s.poll_s)
            snap, errors = self._peek(alert.target, snap, errors)
            if errors > 5:
                return None, "lost contact with the cluster while verifying", snap, False
            if errors:
                continue
            if not self._ours(snap, inc, action, before):
                return None, "someone else changed the deployment while verifying", snap, False
            if snap.restarts > base:
                return False, "containers are still crashing after the change", snap, True
            if set(snap.pods) != pods:  # scaled or rescheduled: start counting from these pods
                base, pods, readings = snap.restarts, set(snap.pods), []
            seen = seen or alert.container in snap.percent
            if alert.container in snap.percent:
                readings.append((self.clock(), snap.percent[alert.container]))
        if not self._memory_matters(alert, action):
            return True, f"stable for {self.s.soak_s}s: all pods available, no new crashes", snap, False
        if not snap.rolled_out:
            return False, "pods did not stay available", snap, True
        if not seen or alert.container not in snap.percent:
            return None, "pods are up but memory metrics are missing, so recovery cannot be confirmed", snap, False
        pct = snap.percent[alert.container]
        if pct >= self.s.threshold:
            return False, f"memory is still at {pct:.0f}% after {self.s.soak_s}s", snap, False
        # start-up growth levels off; a leak keeps going. Judge only the second half of the check.
        mid = end - self.s.soak_s / 2
        late = [p for t, p in readings if t >= mid]
        if len(late) >= 2 and late[-1] - late[0] >= self.s.leak_points:
            return (False, f"memory is still climbing ({late[0]:.0f}% to {late[-1]:.0f}% of the limit in the last "
                    f"{self.s.soak_s // 2}s), so it will run out again: likely a leak, which needs a code fix",
                    snap, True)
        return True, f"stable for {self.s.soak_s}s: no crashes, memory at {pct:.0f}% of the limit", snap, False

    def _peek(self, t: Target, last: Snapshot | None, errors: int) -> tuple[Snapshot | None, int]:
        try:
            return self.k.snapshot(t), 0
        except Exception:
            return last, errors + 1

    # ---------------------------------------------------------------- undo
    def _undo(self, inc: str, t: Target, old: Container, action: Action, why: str) -> None:
        for _ in range(4):
            if self.paused():
                return self._finish(inc, Status.FAILED, f"{why}; not undone because the kill switch is on")
            snap = self.k.snapshot(t)
            cur = snap.container(old.name)
            if cur is None or cur.limit != to_mi(action.memory_bytes) or snap.template_incident != inc:
                return self._finish(inc, Status.FAILED, f"{why}; not undone because someone changed it since")
            try:
                self.k.set_memory(snap, old.name, old.limit, old.request, inc)
            except Conflict:
                self.sleep(0.5)
                continue
            except (Refused, Ambiguous) as e:
                return self._finish(inc, Status.UNKNOWN, f"{why}; undo outcome unclear: {e}")
            back = self.k.snapshot(t).container(old.name)
            if back and back.limit == old.limit:
                return self._finish(inc, Status.ROLLED_BACK, f"{why}; limit put back to {old.limit}, needs a person")
            return self._finish(inc, Status.UNKNOWN, f"{why}; undo was sent but not confirmed")
        self._finish(inc, Status.FAILED, f"{why}; could not undo, the deployment kept changing")

    def _finish(self, inc: str, st: Status, detail: str) -> None:
        self.store.update(inc, status=st, detail=detail, finished=self.clock())
        self.store.audit("controller", st.value, inc, {"detail": detail})
        log.info("incident %s %s: %s", inc, st.value, detail)
        try:
            self.notify(inc)
        except Exception:
            log.exception("notify %s", inc)
