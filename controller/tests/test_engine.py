"""Incident lifecycle: act, verify, undo, escalate, survive crashes and races."""
from __future__ import annotations

import pytest

from nightvigil.k8s import Ambiguous, Conflict, Refused
from nightvigil.models import AlertKind, Status

from .conftest import T, alert


def later(clock, s=120):
    clock.t += s


# --------------------------------------------------------------- outcomes are measured
def test_restart_is_resolved_only_after_a_soak(make, k, store, clock):
    t0 = clock.t
    inc, new = make().submit(alert())
    r = store.get(inc)
    assert new and r["status"] == "resolved" and k.writes == [("restart", "shop/api")]
    assert clock.t - t0 >= 60 and r["before"] and r["after"]


def test_still_high_memory_is_failed_not_success(make, k, store):
    k.pct = 93.0
    inc, _ = make().submit(alert())
    assert store.get(inc)["status"] == "failed"


def test_missing_metrics_is_unknown_not_success(make, k, store):
    k.no_metrics = True
    inc, _ = make().submit(alert())
    assert store.get(inc)["status"] == "unknown"


def test_stuck_rollout_is_failed(make, k, store):
    k.stuck = True
    inc, _ = make().submit(alert())
    assert store.get(inc)["status"] == "failed"


# --------------------------------------------------------------- escalation uses stored facts
def test_recurrence_raises_memory_then_hands_over(make, k, store, clock):
    e = make()
    e.submit(alert())
    later(clock)
    b, _ = e.submit(alert())
    later(clock)
    c, _ = e.submit(alert())
    assert k.writes == [("restart", "shop/api"), ("memory", "shop/api", "200Mi", None)]
    assert store.get(b)["status"] == "resolved" and store.get(c)["status"] == "escalated"


def test_old_restart_does_not_count_as_recurrence(make, k, clock):
    e = make()
    e.submit(alert())
    later(clock, 3600)
    e.submit(alert())
    assert [w[0] for w in k.writes] == ["restart", "restart"]


def test_oom_skips_the_pointless_restart(make, k):
    make().submit(alert(AlertKind.OOM_KILLED))
    assert k.writes == [("memory", "shop/api", "200Mi", None)]


def test_non_memory_crash_is_never_touched(make, k, store):
    inc, _ = make().submit(alert(AlertKind.CRASH_LOOP))
    assert k.writes == [] and store.get(inc)["status"] == "escalated"


def test_guaranteed_pods_stay_guaranteed(make, k):
    k.request = "100Mi"
    make().submit(alert(AlertKind.OOM_KILLED))
    assert k.writes == [("memory", "shop/api", "200Mi", "200Mi")]


# --------------------------------------------------------------- undo
def test_useless_memory_raise_is_undone(make, k, store):
    k.crash_above_write = True
    inc, _ = make().submit(alert(AlertKind.OOM_KILLED))
    assert [w[2] for w in k.writes] == ["200Mi", "100Mi"] and k.limit == "100Mi"
    assert store.get(inc)["status"] == "rolled_back"


def test_undo_restores_the_owners_request(make, k):
    k.request, k.crash_above_write = "100Mi", True
    make().submit(alert(AlertKind.OOM_KILLED))
    assert (k.limit, k.request) == ("100Mi", "100Mi")


def test_undo_never_overwrites_someone_elses_change(make, k, store):
    k.crash_above_write = True

    def human(c):
        if len(c.writes) == 1 and c.limit == "200Mi":
            c.limit, c.rv = "300Mi", c.rv + 1
    k.on_snapshot = human
    inc, _ = make().submit(alert(AlertKind.OOM_KILLED))
    assert k.limit == "300Mi" and len(k.writes) == 1 and store.get(inc)["status"] == "failed"


def test_kill_switch_blocks_undo_too(make, k, store):
    k.crash_above_write = True

    def off(c):
        c.off = bool(c.writes)
    k.on_snapshot = off
    inc, _ = make().submit(alert(AlertKind.OOM_KILLED))
    assert len(k.writes) == 1 and "kill switch" in store.get(inc)["detail"]


# --------------------------------------------------------------- races, crashes, uncertainty
def test_conflict_rechecks_and_retries(make, k, store):
    k.fail = [Conflict("x"), Conflict("x")]
    inc, _ = make().submit(alert())
    assert k.writes == [("restart", "shop/api")] and store.get(inc)["status"] == "resolved"


def test_endless_conflicts_give_up_without_counting_as_action(make, k, store):
    k.fail = [Conflict("x")] * 4
    inc, _ = make().submit(alert())
    r = store.get(inc)
    assert k.writes == [] and r["status"] == "denied" and r["acted"] is None


def test_opt_out_between_planning_and_writing_wins(make, k, store):
    def opt_out(c):
        if c.snaps == 2:
            c.ann.clear()
    k.on_snapshot = opt_out
    inc, _ = make().submit(alert())
    assert k.writes == [] and store.get(inc)["status"] == "denied"


def test_timeout_after_landing_is_detected_not_repeated(make, k, store):
    k.fail = ["landed-then-timeout"]
    inc, _ = make().submit(alert())
    assert k.writes == [("restart", "shop/api")] and store.get(inc)["status"] == "resolved"


def test_timeout_without_landing_is_unknown_and_not_retried(make, k, store):
    k.fail = [Ambiguous("timeout")]
    inc, _ = make().submit(alert())
    assert k.writes == [] and store.get(inc)["status"] == "unknown"


def test_refused_by_kubernetes_is_failed(make, k, store):
    k.fail = [Refused("403")]
    inc, _ = make().submit(alert())
    r = store.get(inc)
    assert r["status"] == "failed" and r["acted"] is None


def test_someone_else_deploying_during_verification_is_unknown(make, k, store):
    def deploy(c):
        if c.writes and c.snaps > 5:
            c.stamp = "other"
    k.on_snapshot = deploy
    inc, _ = make().submit(alert())
    assert store.get(inc)["status"] == "unknown" and len(k.writes) == 1


def test_crash_mid_action_is_reported_never_replayed(make, k, store):
    e = make()
    inc = store.open(T, "memory_pressure", alert().model_dump(mode="json"))
    store.update(inc, status=Status.EXECUTING)
    assert store.recover() == [inc] and store.get(inc)["status"] == "unknown" and k.writes == []
    assert e.approve(inc, "x") == "not awaiting approval"


def test_repeats_join_the_incident_and_cannot_extend_the_cooldown(make, k, store, clock):
    e = make()
    inc, _ = e.submit(alert())
    for _ in range(5):
        later(clock, 10)
        assert e.submit(alert()) == (inc, False)
    later(clock, 11)
    assert e.submit(alert())[1] is True


# --------------------------------------------------------------- people
def test_observe_mode_never_writes(make, k, store):
    e = make(mode="observe")
    for kind in AlertKind:
        e.submit(alert(kind))
        later(e.clock)
    assert k.writes == []


def test_approval_runs_once(make, k, store):
    e = make(mode="approve")
    inc, _ = e.submit(alert())
    assert k.writes == [] and store.get(inc)["status"] == "awaiting_approval"
    assert e.approve(inc, "gaurav") == "approved" and e.approve(inc, "gaurav") == "not awaiting approval"
    assert k.writes == [("restart", "shop/api")]


def test_late_approval_expires(make, k, store, clock):
    e = make(mode="approve")
    inc, _ = e.submit(alert())
    later(clock, 1000)
    assert e.approve(inc, "g") == "expired" and k.writes == [] and store.get(inc)["status"] == "expired"


def test_janitor_expires_and_frees_the_target(make, k, store, clock):
    e = make(mode="approve")
    e.submit(alert())
    later(clock, 1000)
    e.expire()
    later(clock)
    assert e.submit(alert())[1] is True


def test_rejection_is_final(make, k, store):
    e = make(mode="approve")
    inc, _ = e.submit(alert())
    assert e.reject(inc, "g", "deploy day") == "rejected" and e.approve(inc, "g") == "not awaiting approval"
    assert k.writes == []


def test_approved_memory_change_is_void_if_the_limit_moved(make, k, store):
    e = make(mode="approve")
    inc, _ = e.submit(alert(AlertKind.OOM_KILLED))
    k.limit = "120Mi"
    e.approve(inc, "g")
    assert k.writes == [] and store.get(inc)["status"] == "denied"


@pytest.mark.parametrize("via", ["configmap", "api"])
def test_kill_switch_beats_an_approval(make, k, store, via):
    e = make(mode="approve")
    inc, _ = e.submit(alert())
    if via == "api":
        store.set_flag("paused", True)
    else:
        k.off = True
    e.approve(inc, "g")
    assert k.writes == [] and store.get(inc)["status"] == "denied"


def test_rate_limit_stops_a_flapping_deployment(make, k, clock):
    e = make(escalation_window_s=1)
    for _ in range(8):
        e.submit(alert())
        later(clock, 130)
    assert len(k.writes) == 4


# --------------------------------------------------------------- audit
def test_audit_chain_detects_edits(make, store):
    make().submit(alert())
    assert store.verify_audit() is None
    store.db.execute("UPDATE audit SET data='{}' WHERE seq=2")
    assert store.verify_audit() == 2


def test_every_write_is_audited_before_it_happens(make, k, store):
    inc, _ = make().submit(alert())
    ev = [a["event"] for a in store.audit_log(inc)[::-1]]
    assert ev == ["alert", "planned", "allow", "writing", "written", "resolved"]


# --------------------------------------------------------------- added after breaking guards on purpose
def test_unlanded_write_never_reaches_verification(make, k, store):
    k.fail = [Ambiguous("timeout")]
    inc, _ = make().submit(alert())
    assert "unclear" in store.get(inc)["detail"]
    assert "written" not in [a["event"] for a in store.audit_log(inc)]


def test_missing_metrics_is_explained(make, k, store):
    k.no_metrics = True
    inc, _ = make().submit(alert())
    assert "metrics are missing" in store.get(inc)["detail"]


def test_undo_leaves_a_newer_deploy_alone_even_with_the_same_limit(make, k, store):
    e = make()

    def watch(inc, a, action=None, before=None):  # verification fails, and a person redeploys right after it
        snap = k.snapshot(a.target)
        k.stamp = "human"
        return False, "still crashing", snap, True
    e._watch = watch
    inc, _ = e.submit(alert(AlertKind.OOM_KILLED))
    assert len(k.writes) == 1 and store.get(inc)["status"] == "failed"


def test_switching_to_observe_stops_an_unapproved_action(make, k, store):
    e = make()

    def to_observe(c):
        if c.snaps == 2:
            e.s = e.s.model_copy(update={"mode": "observe"})
    k.on_snapshot = to_observe
    inc, _ = e.submit(alert())
    assert k.writes == [] and store.get(inc)["status"] == "denied"


def test_claim_is_atomic(store):
    inc = store.open(T, "memory_pressure", {})
    assert store.claim(inc, Status.OPEN, Status.EXECUTING) is True
    assert store.claim(inc, Status.OPEN, Status.EXECUTING) is False


def test_a_person_is_asked_once_not_every_minute(make, k, store, clock):
    e = make()
    inc, _ = e.submit(alert(AlertKind.CRASH_LOOP))
    later(clock, 1700)
    assert e.submit(alert(AlertKind.CRASH_LOOP)) == (inc, False)
    later(clock, 200)
    assert e.submit(alert(AlertKind.CRASH_LOOP))[1] is True
