"""Regression tests for what version 1 actually did when probed, plus the policy limits."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from nightvigil.config import Settings
from nightvigil.models import Action, ActionType, Alert, AlertKind, Target, parse_bytes
from nightvigil.planner import Plan
from nightvigil.policy import History, candidates, check

from .conftest import T, alert, mem, settings


class Says:
    """A planner that always returns a given action, however unreasonable."""
    def __init__(self, a):
        self.a = a

    def choose(self, *_):
        return Plan(self.a, "test")


# --------------------------------------------------------------- version 1 failures
@pytest.mark.parametrize("mi", [500 * 1024, 900 * 1024])
def test_v1_unlimited_memory_is_denied(k, mi):
    d = check(settings(), mem(mi), k.snapshot(T), History(), paused=False)
    assert d.verdict == "deny" and any("cap" in r for r in d.reasons) and any("2x" in r for r in d.reasons)


def test_v1_shrinking_memory_is_denied(k):
    assert check(settings(), mem(1), k.snapshot(T), History(), paused=False).verdict == "deny"


def test_v1_free_text_is_not_an_action():
    for bad in ("patch memory to 900Gi", "do NOT restart", "rollback"):
        with pytest.raises(ValidationError):
            Action(type=bad)
    assert {a.value for a in ActionType} == {"restart", "set_memory", "escalate"}  # no fake rollback


def test_v1_wrong_target_acts_only_on_the_alerting_deployment(make, k):
    e = make()
    e.submit(alert(target=Target(namespace="shop", deployment="payments-api")))
    assert k.writes == [("restart", "shop/payments-api")]


def test_v1_planner_cannot_invent_an_action(make, k, store):
    inc, _ = make(Says(mem(199))).submit(alert())
    assert k.writes == [] and store.get(inc)["status"] == "unknown"


def test_v1_prompt_injection_in_logs_cannot_widen_the_options(k):
    ids = [c.id for c in candidates(settings(), alert(), k.snapshot(T), History())]
    assert ids == ["restart", "escalate"]


# --------------------------------------------------------------- policy
@pytest.mark.parametrize("change,why", [
    (lambda k: k.ann.clear(), "opted in"),
    (lambda k: k.ann.update({"nightvigil.io/enabled": "True"}), "opted in"),
    (lambda k: setattr(k, "replicas", 0), "scaled to zero"),
])
def test_owner_state_blocks_every_write(k, change, why):
    change(k)
    for a in (Action(type=ActionType.RESTART, container="app"), mem(150)):
        d = check(settings(), a, k.snapshot(T), History(), paused=False)
        assert d.verdict == "deny" and any(why in r for r in d.reasons)


def test_owner_may_lower_the_cap_but_never_raise_it(k):
    k.ann["nightvigil.io/max-memory"] = "120Mi"
    assert check(settings(), mem(150), k.snapshot(T), History(), paused=False).verdict == "deny"
    k.ann["nightvigil.io/max-memory"] = "64Gi"
    k.limit = "2Gi"
    assert check(settings(), mem(2100), k.snapshot(T), History(), paused=False).verdict == "deny"


def test_unreadable_owner_cap_fails_closed(k):
    k.ann["nightvigil.io/max-memory"] = "lots"
    assert check(settings(), mem(150), k.snapshot(T), History(), paused=False).verdict == "deny"
    assert [c.type for c in candidates(settings(), alert(AlertKind.OOM_KILLED), k.snapshot(T), History())] == \
        [ActionType.ESCALATE]


@pytest.mark.parametrize("h,why", [(History(actions_hour=4), "per hour reached for this"),
                                   (History(global_hour=10), "global")])
def test_rate_limits(k, h, why):
    d = check(settings(), Action(type=ActionType.RESTART, container="app"), k.snapshot(T), h, paused=False)
    assert d.verdict == "deny" and why in d.reasons[0]


def test_unmanaged_namespace_and_unknown_container(k):
    other = Target(namespace="bank", deployment="api")
    a = Action(type=ActionType.RESTART, container="app")
    assert check(settings(), a, k.snapshot(other), History(), paused=False).verdict == "deny"
    a = Action(type=ActionType.RESTART, container="sidecar")
    assert check(settings(), a, k.snapshot(T), History(), paused=False).verdict == "deny"


def test_modes(k):
    r, snap = Action(type=ActionType.RESTART, container="app"), k.snapshot(T)

    def v(a, **kw):
        return check(settings(**kw), a, snap, History(), paused=False).verdict
    assert v(r, mode="observe") == "observe"
    assert v(r, mode="approve") == "approve"
    assert v(r) == "allow"
    assert v(mem(150), auto_memory=False) == "approve"
    assert v(mem(150), auto_memory=True) == "allow"


# --------------------------------------------------------------- configuration and parsing
def test_defaults_are_the_safe_ones():
    s = Settings(namespaces=["shop"], alert_secret="s" * 16, admin_token="t" * 16)
    assert (s.mode, s.auto_memory, s.llm_send_logs, s.planner) == ("observe", False, False, "rules")


@pytest.mark.parametrize("env", [
    {"NV_NAMESPACES": "kube-system"}, {"NV_NAMESPACES": ""}, {"NV_NAMESPACES": "nightvigil"},
    {"NV_ALERT_SECRET": "short"}, {"NV_ADMIN_TOKEN": ""}, {"NV_MAX_FACTOR": "10"}, {"NV_MEMORY_CAP": "big"},
    {"NV_MODE": "yolo"},
])
def test_unsafe_configuration_refuses_to_start(env):
    ok = {"NV_NAMESPACES": "shop", "NV_ALERT_SECRET": "s" * 16, "NV_ADMIN_TOKEN": "t" * 16}
    Settings.from_env(ok)
    with pytest.raises(ValueError):
        Settings.from_env({**ok, **env})


@pytest.mark.parametrize("q,n", [("128Mi", 128 * 2**20), ("1Gi", 2**30), ("500M", 5 * 10**8), ("1024", 1024),
                                 ("1500m", 1), ("0.5Gi", 2**29)])
def test_quantities(q, n):
    assert parse_bytes(q) == n


@pytest.mark.parametrize("q", ["", "-1Mi", "1mi", "1 Mi", "1e3", "NaN", "10MiB"])
def test_bad_quantities_raise(q):
    with pytest.raises(ValueError):
        parse_bytes(q)


@pytest.mark.parametrize("name", ["../x", "A", "a b", "", "-a", "a" * 64, "a\n"])
def test_names_are_validated(name):
    with pytest.raises(ValidationError):
        Alert(target={"namespace": "shop", "deployment": name}, container="app", kind="oom_killed")


@pytest.mark.parametrize("upd,why", [({"paused": True}, "paused by its owner"),
                                     ({"generation": 5}, "in progress"), ({"updated": 1}, "in progress")])
def test_owner_rollouts_are_left_alone(k, upd, why):
    snap = k.snapshot(T).model_copy(update=upd)
    d = check(settings(), Action(type=ActionType.RESTART, container="app"), snap, History(), paused=False)
    assert d.verdict == "deny" and why in d.reasons[0]
