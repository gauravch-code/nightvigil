"""HTTP API. Alerts are HMAC-signed by the detector; everything else needs the admin token."""
from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ValidationError

from .config import Settings
from .engine import Engine
from .models import Alert, Status
from .store import Store

MAX_BODY, SKEW_S = 4096, 60


def sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


class Note(BaseModel):
    actor: str = "admin"
    why: str = ""


def create_app(s: Settings, engine: Engine, store: Store) -> FastAPI:
    stop = threading.Event()

    def janitor():
        while not stop.wait(15):
            try:
                engine.expire()
            except Exception:
                logging.getLogger("nightvigil").exception("janitor")

    @asynccontextmanager
    async def life(_: FastAPI):
        threading.Thread(target=janitor, daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="nightvigil", lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    seen: dict[str, float] = {}
    seen_lock = threading.Lock()

    def admin(authorization: str = Header(default="")) -> None:
        if not hmac.compare_digest(authorization.encode(), f"Bearer {s.admin_token}".encode()):
            raise HTTPException(401, "admin token required")

    @app.post("/v1/alerts", status_code=202)
    async def alerts(req: Request, x_timestamp: str = Header(default=""), x_signature: str = Header(default="")):
        body = await req.body()
        if len(body) > MAX_BODY:
            raise HTTPException(413, "too large")
        if not hmac.compare_digest(sign(s.alert_secret, x_timestamp, body).encode(), x_signature.encode()):
            raise HTTPException(401, "bad signature")
        now = time.time()
        if not x_timestamp.isdigit() or abs(now - int(x_timestamp)) > SKEW_S:
            raise HTTPException(401, "stale timestamp")
        with seen_lock:
            for k in [k for k, t in seen.items() if now - t > 2 * SKEW_S]:
                del seen[k]
            if x_signature in seen:
                raise HTTPException(409, "replayed")
            seen[x_signature] = now
        try:
            a = Alert.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "invalid alert") from None
        if a.target.namespace not in s.namespaces:
            raise HTTPException(403, "namespace not managed")
        inc, new = engine.submit(a)
        return {"incident": inc, "new": new}

    @app.get("/v1/incidents", dependencies=[Depends(admin)])
    def incidents(limit: int = 50, status: str | None = None):
        return store.list(min(max(limit, 1), 500), status)

    @app.get("/v1/incidents/{inc}", dependencies=[Depends(admin)])
    def incident(inc: str):
        r = store.get(inc)
        if not r:
            raise HTTPException(404)
        return {**r, "audit": store.audit_log(inc)[::-1]}

    @app.post("/v1/incidents/{inc}/approve", dependencies=[Depends(admin)])
    def approve(inc: str, n: Note):
        return {"result": engine.approve(inc, n.actor[:80])}

    @app.post("/v1/incidents/{inc}/reject", dependencies=[Depends(admin)])
    def reject(inc: str, n: Note):
        return {"result": engine.reject(inc, n.actor[:80], n.why)}

    @app.post("/v1/pause", dependencies=[Depends(admin)])
    def pause(n: Note):
        store.set_flag("paused", True)
        store.audit(n.actor[:80], "paused", None, {"why": n.why[:300]})
        return {"paused": True}

    @app.post("/v1/resume", dependencies=[Depends(admin)])
    def resume(n: Note):
        store.set_flag("paused", False)
        store.audit(n.actor[:80], "resumed", None, {"why": n.why[:300]})
        return {"paused": engine.paused()}  # the ConfigMap switch may still be on

    @app.get("/v1/audit/verify", dependencies=[Depends(admin)])
    def audit_verify():
        bad = store.verify_audit()
        return {"intact": bad is None, "first_broken": bad}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics():
        rows = store.list(10000)
        out = ["# TYPE nightvigil_incidents gauge"]
        out += [f'nightvigil_incidents{{status="{st.value}"}} {sum(r["status"] == st.value for r in rows)}'
                for st in Status]
        out += ["# TYPE nightvigil_paused gauge", f"nightvigil_paused {int(engine.paused())}"]
        return "\n".join(out) + "\n"

    return app


def build() -> FastAPI:
    from .brain import AgentBrain
    from .k8s import KubeCluster
    from .llm import from_settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = Settings.from_env()
    store = Store(s.db_path)
    for i in store.recover():
        logging.warning("incident %s marked unknown after restart", i)
    from .github import GitHub
    from .gitops import GitOps
    from .notify import Notifier

    k = KubeCluster(s.own_namespace)
    llm = from_settings(s)
    if llm is None:
        logging.warning("no agent model configured: every incident will be handed to a person")
    gh = GitHub(s.github_token, s.github_api_url) if s.github_token else None
    notify = Notifier(s, store, github=gh)
    gitops = GitOps(gh) if gh and s.git_repos else None
    engine = Engine(s, k, store, AgentBrain(s, k, llm), notify=notify, gitops=gitops)
    return create_app(s, engine, store)
