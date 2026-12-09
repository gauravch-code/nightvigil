from __future__ import annotations

import json

from nightvigil.models import AlertKind
from nightvigil.pilot_report import report

from .conftest import alert


def test_report_has_counts_but_no_names(make, k, store, clock):
    e = make()
    e.submit(alert(AlertKind.OOM_KILLED))
    clock.t += 4000
    e.submit(alert(AlertKind.CRASH_LOOP))
    r = report(store.list(), True, clock())
    assert (r["incidents"], r["changes_made"], r["verified_fixed"], r["deployments"]) == (2, 1, 1, 1)
    assert r["median_seconds_alert_to_verified"] >= 60
    assert "shop" not in json.dumps(r) and "api" not in json.dumps(r)


def test_empty_report():
    r = report([], True, 1.0)
    assert r["incidents"] == 0 and r["median_seconds_alert_to_verified"] is None
