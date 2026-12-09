from __future__ import annotations

import pytest

from nightvigil.scan import judge, total

from .conftest import T, settings


def look(k, oom=0, backoff=False, restarts=0):
    snap = k.snapshot(T)
    return judge(settings(), snap, snap.containers[0], restarts, oom, backoff)


def test_healthy_is_not_reported(k):
    assert look(k) is None


@pytest.mark.parametrize("kw,pct,problem,says", [
    ({"oom": 2}, 40, "OOM-killed in 2 pod(s)", "200Mi"),
    ({"backoff": True}, 40, "crash loop, not memory", "person"),
    ({}, 91, "at 91% of its limit", "restart"),
])
def test_findings(k, kw, pct, problem, says):
    k.pct = pct
    f = look(k, **kw)
    assert f.problem == problem and says in f.suggestion


def test_no_limit_is_reported(k):
    k.limit = None
    assert look(k).problem == "no memory limit"


def test_suggestion_respects_the_cap(k):
    k.limit = "2Gi"
    assert "person" in look(k, oom=1).suggestion


def test_shared_counts_have_no_names(k):
    c = total([look(k, oom=1)], 3)
    assert c == {"deployments": 3, "findings": 1, "oom_killed": 1, "near_limit": 0, "crash_loop": 0, "no_limit": 0}
