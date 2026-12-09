"""Privacy-safe summary of a real installation: counts and times only, no names, no logs.

kubectl -n nightvigil exec deploy/nightvigil-controller -- python -m nightvigil.pilot_report
"""
from __future__ import annotations

import json
import statistics
import time

from .cli import call
from .models import Status


def report(rows: list[dict], audit_ok: bool, now: float) -> dict:
    def med(xs):
        return round(statistics.median(xs), 1) if xs else None
    acted = [r for r in rows if r["acted"]]
    fixed = [r for r in acted if r["status"] == Status.RESOLVED.value]
    asked = [r for r in rows if (r["decision"] or {}).get("verdict") == "approve"]
    first = min((r["created"] for r in rows), default=now)
    return {
        "days_since_first_incident": round((now - first) / 86400, 1), "incidents": len(rows),
        "deployments": len({(r["ns"], r["dep"]) for r in rows}),
        "by_status": {s.value: n for s in Status if (n := sum(r["status"] == s.value for r in rows))},
        "by_kind": {k: sum(r["kind"] == k for r in rows) for k in sorted({r["kind"] for r in rows})},
        "changes_made": len(acted), "verified_fixed": len(fixed),
        "undone": sum(r["status"] == Status.ROLLED_BACK.value for r in rows),
        "people_asked": len(asked), "people_said_no": sum(r["status"] == Status.REJECTED.value for r in asked),
        "median_seconds_alert_to_verified": med([r["finished"] - r["created"] for r in fixed]),
        "audit_log_intact": audit_ok}


def main() -> None:
    rows = call("GET", "/v1/incidents?limit=500")
    print(json.dumps(report(rows, call("GET", "/v1/audit/verify")["intact"], time.time()), indent=2))


if __name__ == "__main__":
    main()
