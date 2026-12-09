"""Rollback, scale-up, per-app allowed fixes and per-app mode: what the policy allows, what the engine does,
and what the fixer agent is offered."""
from __future__ import annotations

import json

import pytest

from nightvigil.brain import Plan
from nightvigil.models import Action, ActionType, AlertKind, Revision, repository
from nightvigil.policy import History, check

from .conftest import T, alert, settings
from .test_agents import brain, call, findings

ROLLBACK = Action(type=ActionType.ROLLBACK, container="app", images={"app": "shop:1.2"}, reason="bad deploy")


def scale(n):
    return Action(type=ActionType.SCALE, container="app", replicas=n, reason="overloaded")


class Picks:
    def __init__(self, a):
        self.a = a

    def plan(self, *_):
        return Plan(self.a, "test")


def allow(k, fixes, **more):
    k.ann.update({"nightvigil.io/allow": fixes, **more})


def verdict(k, a, h=None, **kw):
    return check(settings(**kw), a, k.snapshot(T, full=True), h or History(), paused=False)


# --------------------------------------------------------------- the owner decides which fixes exist
def test_rollback_and_scale_are_off_unless_the_owner_allows_them(k):
    k.ann["nightvigil.io/max-replicas"] = "6"
    for a in (ROLLBACK, scale(3)):
        d = verdict(k, a)
        assert d.verdict == "deny" and any("not allowed" in r for r in d.reasons)


def test_an_owner_can_take_away_restart(k):
    allow(k, "memory")
    d = verdict(k, Action(type=ActionType.RESTART, container="app"))
    assert d.verdict == "deny" and "restart" in d.reasons[0]


def test_unknown_words_in_the_allow_list_grant_nothing(k):
    allow(k, "rollback-everything, delete ,  ")
    assert verdict(k, Action(type=ActionType.RESTART, container="app")).verdict == "deny"


@pytest.mark.parametrize("own,cluster,want", [("observe", "auto", "observe"), ("approve", "auto", "approve"),
                                              ("auto", "approve", "approve"), ("auto", "observe", "observe"),
                                              ("yolo", "auto", "observe")])
def test_an_app_can_be_stricter_than_the_cluster_never_looser(k, own, cluster, want):
    k.ann["nightvigil.io/mode"] = own
    assert verdict(k, Action(type=ActionType.RESTART, container="app"), mode=cluster).verdict == want


# --------------------------------------------------------------- rollback
def test_rollback_to_the_previous_images_is_allowed(k):
    allow(k, "rollback")
    assert verdict(k, ROLLBACK).verdict == "allow"


def test_rollback_works_while_the_bad_rollout_is_stuck(k):
    allow(k, "rollback")
    k.replicas = 4
    snap = k.snapshot(T, full=True).model_copy(update={"updated": 2})
    assert check(settings(), ROLLBACK, snap, History(), paused=False).verdict == "allow"
    restart = Action(type=ActionType.RESTART, container="app")
    assert check(settings(), restart, snap, History(), paused=False).verdict == "deny"


@pytest.mark.parametrize("prev,images,why", [
    (dict(image_only=False), None, "changed more than images"),
    (dict(current_age_s=8 * 3600), None, "older than"),
    ({}, {"app": "shop:0.9"}, "exactly the images of revision 4"),
    (dict(images={"app": "evil.io/shop:1.2"}), {"app": "evil.io/shop:1.2"}, "not the repository"),
    (dict(images={"app": "shop:1.3"}), {"app": "shop:1.3"}, "would change nothing"),
])
def test_rollback_limits(k, prev, images, why):
    allow(k, "rollback")
    k.prev = k.prev.model_copy(update=prev)
    a = ROLLBACK.model_copy(update={"images": images}) if images else ROLLBACK
    d = verdict(k, a)
    assert d.verdict == "deny" and any(why in r for r in d.reasons), d.reasons


def test_one_rollback_a_day(k):
    allow(k, "rollback")
    d = verdict(k, ROLLBACK, History(rollbacks_day=1))
    assert d.verdict == "deny" and "rolled back" in d.reasons[0]


def test_no_earlier_revision_no_rollback(k):
    allow(k, "rollback")
    k.prev = None
    assert "no earlier revision" in verdict(k, ROLLBACK).reasons[0]


@pytest.mark.parametrize("image,repo", [("shop:1.2", "shop"), ("ghcr.io/a/shop:1.2", "ghcr.io/a/shop"),
                                        ("registry:5000/shop", "registry:5000/shop"),
                                        ("registry:5000/shop:2@sha256:ab", "registry:5000/shop")])
def test_repository_is_read_like_the_admission_policy_reads_it(image, repo):
    assert repository(image) == repo


def test_rollback_end_to_end(make, k, store):
    allow(k, "rollback")
    e = make(brain=Picks(ROLLBACK))
    inc, _ = e.submit(alert(AlertKind.IMAGE_PULL))
    assert k.writes == [("rollback", "shop/api", "shop:1.2")] and k.image == "shop:1.2"
    assert store.get(inc)["status"] == "resolved"


def test_a_rollback_that_does_not_help_is_reported_not_repeated(make, k, store):
    allow(k, "rollback")
    k.crash_above_write = True
    e = make(brain=Picks(ROLLBACK))
    inc, _ = e.submit(alert(AlertKind.CRASH_LOOP))
    r = store.get(inc)
    assert r["status"] == "failed" and "not just a bad image" in r["detail"] and len(k.writes) == 1


# --------------------------------------------------------------- scale
@pytest.mark.parametrize("ann,auto,n,why", [
    ({}, False, 3, "has not set"),
    ({"nightvigil.io/max-replicas": "6"}, True, 3, "autoscaler"),
    ({"nightvigil.io/max-replicas": "6"}, None, 3, "autoscaler"),
    ({"nightvigil.io/max-replicas": "6"}, False, 2, "only be raised"),
    ({"nightvigil.io/max-replicas": "6"}, False, 5, "double"),
    ({"nightvigil.io/max-replicas": "3"}, False, 4, "maximum of 3"),
    ({"nightvigil.io/max-replicas": "lots"}, False, 3, "has not set"),
])
def test_scale_limits(k, ann, auto, n, why):
    allow(k, "scale", **ann)
    k.autoscaled = auto
    d = verdict(k, scale(n))
    assert d.verdict == "deny" and any(why in r for r in d.reasons), d.reasons


def test_scale_within_the_owners_maximum(k):
    allow(k, "scale", **{"nightvigil.io/max-replicas": "4"})
    assert verdict(k, scale(4)).verdict == "allow"
    assert verdict(k, scale(4), History(scales_day=2)).verdict == "deny"


def test_scale_end_to_end(make, k, store):
    allow(k, "scale", **{"nightvigil.io/max-replicas": "4"})
    e = make(brain=Picks(scale(3)))
    inc, _ = e.submit(alert(AlertKind.NOT_READY))
    assert k.writes == [("scale", "shop/api", 3)] and store.get(inc)["status"] == "resolved"


def test_more_replicas_that_do_not_help_are_left_for_a_person(make, k, store):
    allow(k, "scale", **{"nightvigil.io/max-replicas": "4"})
    k.crash_above_write = True
    e = make(brain=Picks(scale(4)))
    inc, _ = e.submit(alert(AlertKind.NOT_READY))
    r = store.get(inc)
    assert k.writes == [("scale", "shop/api", 4)] and r["status"] == "failed"
    assert "a person should decide" in r["detail"]


def test_scale_verification_notices_a_later_change(make, k, store):
    allow(k, "scale", **{"nightvigil.io/max-replicas": "4"})
    k.on_snapshot = lambda c: setattr(c, "stamp", "someone") if c.writes else None  # a person deploys meanwhile
    e = make(brain=Picks(scale(4)))
    inc, _ = e.submit(alert(AlertKind.NOT_READY))
    assert len(k.writes) == 1 and store.get(inc)["status"] == "unknown"


def test_an_approved_fix_is_void_if_the_deployment_changed_meanwhile(make, k, store):
    allow(k, "rollback")
    e = make(brain=Picks(ROLLBACK), mode="approve")
    inc, _ = e.submit(alert(AlertKind.IMAGE_PULL))
    k.gen += 1  # someone edited the deployment while it waited for approval
    e.approve(inc, "g")
    assert k.writes == [] and "changed since this was planned" in store.get(inc)["detail"]


# --------------------------------------------------------------- what the fixer is offered
def fixer_tools(k):
    b, m = brain(k, [findings("bad_image")], [call("hand_to_person", reason="x", suggested_fix="")])
    b.plan(alert(AlertKind.IMAGE_PULL), k.snapshot(T, full=True), History())
    return set(m.seen[-1]["tools"]), json.loads(m.seen[-1]["messages"][-1]["content"].split("\n", 1)[1]
                                                .split("\n\nInvestigator")[0])


def test_the_fixer_only_gets_the_fixes_the_owner_allows(k):
    tools, facts = fixer_tools(k)
    assert tools == {"restart_deployment", "raise_memory_limit", "hand_to_person"}
    assert facts["policy_limits"]["fixes_the_owner_allows"] == ["memory", "restart"]
    allow(k, "rollback,scale", **{"nightvigil.io/max-replicas": "4"})
    tools, facts = fixer_tools(k)
    assert tools == {"roll_back", "scale_up", "hand_to_person"}
    assert facts["rollback"]["possible"] and facts["rollback"]["previous_images"] == {"app": "shop:1.2"}


def test_the_fixer_cannot_choose_the_rollback_image(k):
    allow(k, "rollback")
    b, _ = brain(k, [findings("bad_image")], [call("roll_back", reason="bad tag", images={"app": "evil:1"})],
                 [call("roll_back", reason="bad tag")])
    p = b.plan(alert(AlertKind.IMAGE_PULL), k.snapshot(T, full=True), History())
    assert p.action.type is ActionType.ROLLBACK and p.action.images == {"app": "shop:1.2"}


def test_a_rollback_the_facts_rule_out_is_still_denied(make, k, store):
    allow(k, "rollback")
    k.prev = Revision(number=4, images={"app": "shop:1.2"}, image_only=False, current_age_s=60)
    e = make(brain=Picks(ROLLBACK))
    inc, _ = e.submit(alert(AlertKind.CRASH_LOOP))
    assert k.writes == [] and store.get(inc)["status"] == "denied"
