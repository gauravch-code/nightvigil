from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from nightvigil.api import create_app, sign
from nightvigil.redact import redact

from .conftest import alert

BODY = alert().model_dump_json().encode()
ADMIN = {"Authorization": "Bearer " + "t" * 16}


@pytest.fixture
def api(make, store):
    e = make(mode="observe")
    return TestClient(create_app(e.s, e, store))


def post(api, body=BODY, ts=None, secret="s" * 16, sig=None):
    ts = ts or str(int(time.time()))
    sig = sig or sign(secret, ts, body)
    return api.post("/v1/alerts", content=body, headers={"x-timestamp": ts, "x-signature": sig})


def test_signed_alert_is_accepted_once(api):
    ts = str(int(time.time()))
    assert post(api, ts=ts).status_code == 202
    assert post(api, ts=ts).status_code == 409


@pytest.mark.parametrize("kw,code", [
    ({"secret": "wrong" * 4}, 401), ({"sig": "0" * 64}, 401), ({"sig": "é"}, 401), ({"ts": "1"}, 401),
    ({"ts": "abc"}, 401), ({"body": b"{}"}, 422), ({"body": b"x" * 5000}, 413),
    ({"body": BODY.replace(b"shop", b"bank")}, 403),
    ({"body": json.dumps({**json.loads(BODY), "action": "restart"}).encode()}, 422),
])
def test_bad_alerts_are_refused(api, store, kw, code):
    if kw.get("sig") == "é":
        kw = {**kw, "sig": "é".encode("latin-1")}
    assert post(api, **kw).status_code == code and store.list() == []


def test_everything_else_needs_the_admin_token(api):
    for m, p in (("get", "/v1/incidents"), ("post", "/v1/pause"), ("post", "/v1/resume"),
                 ("post", "/v1/incidents/x/approve"), ("get", "/v1/audit/verify")):
        for h in ({}, {"Authorization": "Bearer nope"}):
            assert getattr(api, m)(p, headers=h, **({"json": {}} if m == "post" else {})).status_code == 401


def test_pause_resume_and_metrics(api, make, store):
    assert api.post("/v1/pause", json={"why": "deploy"}, headers=ADMIN).json() == {"paused": True}
    assert "nightvigil_paused 1" in api.get("/metrics").text
    assert api.post("/v1/resume", json={}, headers=ADMIN).json() == {"paused": False}
    assert api.get("/v1/audit/verify", headers=ADMIN).json()["intact"] is True


def test_no_secrets_in_responses(api):
    inc = post(api).json()["incident"]
    text = api.get(f"/v1/incidents/{inc}", headers=ADMIN).text + api.get("/metrics").text
    assert "s" * 16 not in text and "t" * 16 not in text


@pytest.mark.parametrize("line", ["Authorization: Bearer abc9", "password: abc9", "API_KEY=abc9", "token abc9",
                                  '{"password": "abc9"}', "authorization=Basic abc9", "postgres://u:abc9@db/x"])
def test_redaction(line):
    assert "abc9" not in redact("ok " + line + " end")


def test_mcp_server_offers_no_way_to_act_or_approve():
    pytest.importorskip("mcp.server.mcpserver")
    import asyncio

    from nightvigil.mcp_server import mcp
    assert {t.name for t in asyncio.run(mcp.list_tools())} == {"list_incidents", "get_incident", "pause"}
