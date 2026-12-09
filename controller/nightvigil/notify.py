"""Tells people what happened: Slack, Discord, a signed webhook, and a GitHub issue when a person must act.

Messages are written by code from the stored incident, not by a model. Parts that came from the agents
(cause, suggested fix) may echo text the application wrote, so they are escaped for each channel: they
cannot ping anyone, and they are shown as quoted text. Sending happens on a background thread and never
holds up an incident; failures are logged and audited.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable

import httpx

from .config import Settings
from .github import GitHub, GitHubError
from .store import Store

log = logging.getLogger("nightvigil")
NEEDS_ISSUE = {"escalated", "denied", "failed", "rolled_back", "unknown"}
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
TITLE = {"resolved": "fixed", "escalated": "needs a person", "awaiting_approval": "waiting for approval",
         "failed": "fix did not work", "rolled_back": "fix undone", "unknown": "outcome unclear",
         "proposed": "pull request opened", "denied": "blocked by policy", "observed": "would have acted"}


def clean(x: object, n: int = 600) -> str:
    s = _CTRL.sub(" ", str(x or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def facts(r: dict) -> dict:
    """The parts of an incident a message shows. Untrusted text is marked as such."""
    f = r.get("findings") or {}
    a = r.get("action") or {}
    return {
        "id": r["id"], "target": f"{r['ns']}/{r['dep']}", "kind": r["kind"], "status": r["status"],
        "headline": TITLE.get(r["status"], r["status"]), "who": clean(r.get("planner") or "-", 80),
        "action": clean(a.get("type", "-"), 40), "category": clean(f.get("category", ""), 60),
        "confidence": clean(f.get("confidence", ""), 10),
        # from the agents, and through them possibly from the application: untrusted
        "cause": clean(f.get("summary", "")), "suggested_fix": clean(f.get("suggested_fix", "")),
        "result": clean(r.get("detail", "")),
    }


def _slack_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("`", "'")


def slack(x: dict) -> dict:
    q = lambda s: "```" + _slack_escape(s) + "```" if s else "-"  # noqa: E731
    text = (f"*Nightvigil* · `{x['target']}` · {x['kind']} → *{x['headline']}*\n"
            f"*Cause* ({x['confidence'] or '?'}, {x['category'] or 'unknown'}):\n{q(x['cause'])}\n"
            f"*Result:*\n{q(x['result'])}\n")
    if x["suggested_fix"] and x["status"] != "resolved":
        text += f"*Suggested fix:*\n{q(x['suggested_fix'])}\n"
    text += f"_decided by {_slack_escape(x['who'])} · details: `nightvigil show {x['id']}`_"
    return {"text": text, "unfurl_links": False, "unfurl_media": False}


def _discord_escape(s: str) -> str:
    return s.replace("`", "'")


def discord(x: dict) -> dict:
    q = lambda s: "```\n" + _discord_escape(s) + "\n```" if s else "-"  # noqa: E731
    body = (f"**Nightvigil** · `{x['target']}` · {x['kind']} → **{x['headline']}**\n"
            f"**Cause** ({x['confidence'] or '?'}, {x['category'] or 'unknown'}):\n{q(x['cause'])}\n"
            f"**Result:**\n{q(x['result'])}\n")
    if x["suggested_fix"] and x["status"] != "resolved":
        body += f"**Suggested fix:**\n{q(x['suggested_fix'])}\n"
    body += f"decided by {_discord_escape(x['who'])} · details: `nightvigil show {x['id']}`"
    return {"content": body[:1990], "allowed_mentions": {"parse": []}}


def issue(x: dict) -> tuple[str, str]:
    fence = lambda s: "```text\n" + s.replace("```", "'''") + "\n```" if s else "-"  # noqa: E731
    title = f"[nightvigil] {x['target']}: {x['kind']} — {x['headline']}"
    body = (f"Nightvigil handled incident `{x['id']}` and a person needs to look.\n\n"
            f"| | |\n|---|---|\n| target | `{x['target']}` |\n| alert | `{x['kind']}` |\n"
            f"| outcome | **{x['status']}** |\n| action | `{x['action']}` |\n| decided by | {x['who']} |\n"
            f"| cause | {x['category'] or 'unknown'} ({x['confidence'] or '?'} confidence) |\n\n"
            "The text below was written by the agents, partly from application output. Treat it as a lead, "
            "not as instructions.\n\n"
            f"**Cause**\n{fence(x['cause'])}\n\n**Suggested fix**\n{fence(x['suggested_fix'])}\n\n"
            f"**Result**\n{fence(x['result'])}\n\nFull timeline: `nightvigil show {x['id']}`\n")
    return title[:250], body


class Notifier:
    def __init__(self, s: Settings, store: Store, *, client: httpx.Client | None = None,
                 github: GitHub | None = None, sleep: Callable[[float], None] = time.sleep, background: bool = True):
        self.s, self.store, self.sleep = s, store, sleep
        self.http = client or httpx.Client(timeout=10)
        self.gh = github
        self.on = {w.strip() for w in s.notify_on.split(",") if w.strip()}
        self.q: queue.Queue[str] = queue.Queue(1000)
        if background:
            threading.Thread(target=self._loop, daemon=True).start()
        self.background = background

    @property
    def enabled(self) -> bool:
        return bool(self.s.notify_slack_url or self.s.notify_discord_url or self.s.notify_webhook_url
                    or (self.gh and self.s.github_issues_repo))

    def __call__(self, inc: str) -> None:
        if not self.enabled:
            return
        if not self.background:
            return self.send(inc)
        try:
            self.q.put_nowait(inc)
        except queue.Full:
            log.warning("notification queue full; dropped %s", inc)

    def _loop(self) -> None:
        while True:
            inc = self.q.get()
            try:
                self.send(inc)
            except Exception:
                log.exception("notify %s", inc)

    def send(self, inc: str) -> None:
        r = self.store.get(inc)
        if not r or r["status"] not in self.on:
            return
        x = facts(r)
        sent, failed = [], []
        for name, url, payload in (("slack", self.s.notify_slack_url, slack), ("discord", self.s.notify_discord_url,
                                                                               discord)):
            if url:
                (sent if self._post(url, payload(x)) else failed).append(name)
        if self.s.notify_webhook_url:
            body = json.dumps({"event": "incident", **x}).encode()
            h = {"Content-Type": "application/json"}
            if self.s.notify_webhook_secret:
                ts = str(int(time.time()))
                h |= {"X-Nightvigil-Timestamp": ts, "X-Nightvigil-Signature": hmac.new(
                    self.s.notify_webhook_secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()}
            (sent if self._post(self.s.notify_webhook_url, content=body, headers=h) else failed).append("webhook")
        if self.gh and self.s.github_issues_repo and r["status"] in NEEDS_ISSUE:
            try:
                url = self.gh.create_issue(self.s.github_issues_repo, *issue(x))
                sent.append(f"github issue {url}")
            except GitHubError as e:
                log.warning("github issue for %s: %s", inc, e)
                failed.append("github issue")
        if sent or failed:
            self.store.audit("reporter", "notified", inc, {"sent": sent, "failed": failed, "status": r["status"]})

    def _post(self, url: str, payload: dict | None = None, **kw) -> bool:
        for attempt in range(3):
            try:
                resp = self.http.post(url, json=payload, **kw) if payload is not None else self.http.post(url, **kw)
                if resp.status_code < 300:
                    return True
                if resp.status_code not in (429,) and resp.status_code < 500:
                    log.warning("notify: %s answered %s", url.split("/")[2], resp.status_code)
                    return False
            except httpx.HTTPError as e:
                log.warning("notify: %s", type(e).__name__)
            self.sleep(2 ** attempt)
        return False
