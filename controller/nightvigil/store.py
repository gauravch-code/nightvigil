"""SQLite state and a hash-chained audit log (edits to past entries are detectable)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid

from .models import ACTIVE, NEEDS_PERSON, ActionType, Status, Target

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, ns TEXT, dep TEXT, kind TEXT, status TEXT, created REAL, updated REAL, alerts INTEGER,
  alert TEXT, action TEXT, planner TEXT, decision TEXT, before TEXT, after TEXT, detail TEXT, expires REAL,
  acted REAL, finished REAL, findings TEXT, trace TEXT);
CREATE INDEX IF NOT EXISTS ix_inc ON incidents(ns, dep, created);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, event TEXT, incident TEXT, data TEXT,
  prev TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""
_JSON = {"alert", "action", "decision", "before", "after", "findings", "trace"}


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(incidents)")}
        for col in ("findings", "trace"):  # databases created by version 2
            if col not in have:
                self.db.execute(f"ALTER TABLE incidents ADD COLUMN {col} TEXT")
        self.lock = threading.RLock()

    # ---------------------------------------------------------------- incidents
    def open(self, target: Target, kind: str, alert: dict) -> str:
        i, now = uuid.uuid4().hex[:12], time.time()
        with self.lock:
            self.db.execute("INSERT INTO incidents(id,ns,dep,kind,status,created,updated,alerts,alert,detail)"
                            " VALUES(?,?,?,?,?,?,?,1,?,'')",
                            (i, target.namespace, target.deployment, kind, Status.OPEN.value, now, now,
                             json.dumps(alert)))
        self.audit("detector", "alert", i, alert)
        return i

    def update(self, inc: str, **kw) -> None:
        kw["updated"] = time.time()
        vals = [json.dumps(v) if k in _JSON and v is not None else getattr(v, "value", v) for k, v in kw.items()]
        with self.lock:
            self.db.execute(f"UPDATE incidents SET {','.join(k + '=?' for k in kw)} WHERE id=?", [*vals, inc])

    def claim(self, inc: str, frm: Status, to: Status) -> bool:
        """Atomic status change, so two approvals can never both run an action."""
        with self.lock:
            cur = self.db.execute("UPDATE incidents SET status=?, updated=? WHERE id=? AND status=?",
                                  (to.value, time.time(), inc, frm.value))
            return cur.rowcount == 1

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        for k in _JSON:
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def get(self, inc: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM incidents WHERE id=?", (inc,)).fetchone()
        return self._row(r) if r else None

    def list(self, limit: int = 50, status: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM incidents", []
        if status:
            q, a = q + " WHERE status=?", [status]
        with self.lock:
            return [self._row(r) for r in self.db.execute(q + " ORDER BY created DESC LIMIT ?", [*a, limit])]

    def active_or_cooling(self, t: Target, cooldown: float, human: float) -> dict | None:
        """The incident a repeated alert belongs to: one still running, or one that only just ended."""
        a, n, now = ",".join("?" * len(ACTIVE)), ",".join("?" * len(NEEDS_PERSON)), time.time()
        with self.lock:
            r = self.db.execute(
                f"SELECT * FROM incidents WHERE ns=? AND dep=? AND (status IN ({a}) OR updated>?"
                f" OR (status IN ({n}) AND updated>?)) ORDER BY created DESC LIMIT 1",
                [t.namespace, t.deployment, *[s.value for s in ACTIVE], now - cooldown,
                 *[s.value for s in NEEDS_PERSON], now - max(cooldown, human)]).fetchone()
        return self._row(r) if r else None

    def bump(self, inc: str) -> None:
        with self.lock:  # leaves `updated` alone, so repeats cannot extend their own cooldown
            self.db.execute("UPDATE incidents SET alerts=alerts+1 WHERE id=?", (inc,))

    # ---------------------------------------------------------------- history (from stored facts)
    def count_acted(self, since: float, t: Target | None = None, action: ActionType | None = None) -> int:
        q, a = "SELECT action FROM incidents WHERE acted IS NOT NULL AND acted>?", [since]
        if t:
            q, a = q + " AND ns=? AND dep=?", [*a, t.namespace, t.deployment]
        with self.lock:
            rows = self.db.execute(q, a).fetchall()
        return sum(1 for r in rows if not action or json.loads(r["action"])["type"] == action.value)

    def count_status(self, since: float, t: Target, status: Status) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM incidents WHERE created>? AND ns=? AND dep=? AND status=?",
                                   (since, t.namespace, t.deployment, status.value)).fetchone()[0]

    def flag(self, k: str) -> bool:
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return bool(r and r["v"] == "1")

    def set_flag(self, k: str, on: bool) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, "1" if on else "0"))

    def recover(self) -> list[str]:
        """After a crash we do not know whether an action landed. Say so; never repeat it."""
        out = []
        for st in (Status.EXECUTING, Status.VERIFYING):
            for r in self.list(1000, st.value):
                self.update(r["id"], status=Status.UNKNOWN, detail="controller restarted mid-action; check by hand")
                self.audit("controller", "recovered_as_unknown", r["id"], {"was": st.value})
                out.append(r["id"])
        for st in (Status.OPEN, Status.INVESTIGATING):
            for r in self.list(1000, st.value):
                self.update(r["id"], status=Status.EXPIRED, detail="controller restarted before deciding")
        return out

    # ---------------------------------------------------------------- audit
    def audit(self, actor: str, event: str, incident: str | None, data: dict) -> None:
        with self.lock:
            r = self.db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev, ts, d = (r["hash"] if r else ""), time.time(), json.dumps(data, default=str, sort_keys=True)
            self.db.execute("INSERT INTO audit(ts,actor,event,incident,data,prev,hash) VALUES(?,?,?,?,?,?,?)",
                            (ts, actor, event, incident, d, prev, _digest(ts, actor, event, incident, d, prev)))

    def audit_log(self, incident: str | None = None, limit: int = 200) -> list[dict]:
        q, a = "SELECT * FROM audit", []
        if incident:
            q, a = q + " WHERE incident=?", [incident]
        with self.lock:
            return [dict(r) for r in self.db.execute(q + " ORDER BY seq DESC LIMIT ?", [*a, limit])]

    def verify_audit(self) -> int | None:
        """First broken sequence number, or None if the chain is intact."""
        prev = ""
        with self.lock:
            for r in self.db.execute("SELECT * FROM audit ORDER BY seq"):
                good = _digest(r["ts"], r["actor"], r["event"], r["incident"], r["data"], prev)
                if r["prev"] != prev or r["hash"] != good:
                    return r["seq"]
                prev = r["hash"]
        return None
