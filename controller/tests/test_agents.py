"""The agent loop, the model client and the two agents, with a scripted model and no network."""
from __future__ import annotations

import json

import httpx
import pytest

from nightvigil.agent import Agent, Tool, obj, validate
from nightvigil.brain import AgentBrain
from nightvigil.llm import ChatClient, LLMError, from_settings
from nightvigil.models import MI, ActionType, AlertKind
from nightvigil.policy import History

from .conftest import T, alert, settings


def call(name, **args):
    return {"id": f"c-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class Script:
    """A fake model that answers with prepared tool calls and remembers what it was shown."""
    name = "scripted"

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools):
        names = [t["function"]["name"] for t in tools]
        self.seen.append({"messages": json.loads(json.dumps(messages)), "tools": names})
        if not self.replies:
            raise LLMError("script ran out")
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return {"content": r, "tool_calls": []} if isinstance(r, str) else {"content": None, "tool_calls": r}


def done_tool():
    return Tool("done", "finish", obj(answer={"type": "string"}), final=True)


# --------------------------------------------------------------- agent loop
def test_agent_uses_tools_then_finishes():
    seen = []
    look = Tool("look", "look", obj(at={"type": "string"}), lambda a: seen.append(a) or {"found": 3})
    m = Script([call("look", at="pods")], [call("done", answer="three")])
    r = Agent("a", "sys", [look, done_tool()], m).run("task")
    assert r.final == {"answer": "three"} and r.tool == "done" and seen == [{"at": "pods"}]
    assert [s["kind"] for s in r.steps] == ["call", "result", "call", "final"]
    assert json.loads(m.seen[1]["messages"][-1]["content"]) == {"found": 3}  # the model saw the result


@pytest.mark.parametrize("bad", [call("rm_rf"), call("look", at=5), call("look"), call("look", at="x", extra=1),
                                 {"id": "x", "function": {"name": "look", "arguments": "{not json"}}])
def test_bad_calls_never_reach_the_tool_and_the_model_is_told(bad):
    ran = []
    look = Tool("look", "look", obj(at={"type": "string"}), lambda a: ran.append(a))
    m = Script([bad], [call("done", answer="ok")])
    r = Agent("a", "sys", [look, done_tool()], m).run("task")
    assert ran == [] and r.final == {"answer": "ok"}
    assert "error" in json.loads(m.seen[1]["messages"][-1]["content"])


def test_a_failing_tool_is_reported_not_fatal():
    def boom(_):
        raise RuntimeError("api down")
    m = Script([call("look")], [call("done", answer="ok")])
    r = Agent("a", "s", [Tool("look", "l", obj(), boom), done_tool()], m).run("t")
    assert r.final and "api down" in m.seen[1]["messages"][-1]["content"]


def test_runaway_agent_stops_without_a_decision():
    m = Script(*[[call("look")]] * 5)
    r = Agent("a", "s", [Tool("look", "l", obj(), lambda a: {}), done_tool()], m, max_steps=3).run("t")
    assert r.final is None and "3 steps" in r.error and len(m.seen) == 3


def test_chatty_model_is_nudged_to_use_a_tool():
    m = Script("I think it is memory", [call("done", answer="memory")])
    r = Agent("a", "s", [done_tool()], m).run("t")
    assert r.final == {"answer": "memory"} and r.steps[0]["kind"] == "thought"


def test_model_outage_ends_the_run():
    r = Agent("a", "s", [done_tool()], Script(LLMError("429"))).run("t")
    assert r.final is None and r.error.startswith("model unavailable")


def test_schema_subset():
    s = obj(n={"type": "integer", "minimum": 1, "maximum": 5}, e={"type": "string", "enum": ["a"]},
            xs={"type": "array", "maxItems": 2, "items": {"type": "string"}})
    assert validate(s, {"n": 3, "e": "a", "xs": ["q"]}) is None
    for bad in ({"n": 0, "e": "a", "xs": []}, {"n": True, "e": "a", "xs": []}, {"n": 2, "e": "b", "xs": []},
                {"n": 2, "e": "a", "xs": ["1", "2", "3"]}, {"n": 2, "e": "a", "xs": [1]}, []):
        assert validate(s, bad) is not None


# --------------------------------------------------------------- model client
def client(handler, **kw):
    naps = []
    c = ChatClient("http://x/v1", "m", "key", client=httpx.Client(base_url="http://x/v1",
                   transport=httpx.MockTransport(handler)), sleep=naps.append, **kw)
    return c, naps


def ok(msg):
    return httpx.Response(200, json={"choices": [{"message": msg}]})


def test_client_retries_rate_limits_then_answers():
    n = []

    def h(req):
        n.append(json.loads(req.content))
        return httpx.Response(429, headers={"retry-after": "7"}) if len(n) < 3 else ok({"content": "hi"})
    c, naps = client(h)
    assert c.chat([{"role": "user", "content": "x"}], [])["content"] == "hi"
    assert naps.count(7.0) == 2 and n[0]["temperature"] == 0


def test_client_gives_up_cleanly():
    c, _ = client(lambda r: httpx.Response(503), retries=2)
    with pytest.raises(LLMError):
        c.chat([], [])
    c, _ = client(lambda r: httpx.Response(401, text="bad key"))
    with pytest.raises(LLMError, match="401"):
        c.chat([], [])


def test_client_falls_back_when_tool_choice_required_is_rejected():
    seen = []

    def h(req):
        b = json.loads(req.content)
        seen.append(b.get("tool_choice"))
        return httpx.Response(400) if b.get("tool_choice") == "required" else ok({"tool_calls": [call("done")]})
    c, _ = client(h)
    tools = [done_tool().spec()]
    assert c.chat([], tools)["tool_calls"] and c.chat([], tools)["tool_calls"]
    assert seen == ["required", "auto", "auto"]


def test_client_spaces_out_calls_for_free_tiers():
    c, naps = client(lambda r: ok({"content": "x"}), min_interval_s=6)
    c.clock = iter([0.0, 0.0, 1.0, 1.0]).__next__
    c.chat([], [])
    c.chat([], [])
    assert naps == [5.0]


def test_no_model_configured_means_no_client():
    assert from_settings(settings()) is None
    assert from_settings(settings(llm_provider="gemini", llm_api_key="k")).http.base_url.host.startswith(
        "generativelanguage")


def test_api_key_is_not_printed():
    assert "sekrit" not in repr(settings(llm_provider="gemini", llm_api_key="sekrit"))


# --------------------------------------------------------------- the two agents
def findings(category="memory_limit_too_low", fix="raise memory"):
    return call("report_findings", category=category, summary="killed for memory at 100Mi",
                evidence=["exit code 137", "OOMKilled twice"], confidence="high", suggested_fix=fix,
                instructions_found="")


def brain(k, *replies, **kw):
    m = Script(*replies)
    return AgentBrain(settings(**kw), k, m), m


def test_agents_investigate_then_raise_memory(k):
    b, m = brain(k, [call("pod_status")], [call("read_logs", pod="p1", container="app", previous=True, lines=50)],
                 [findings()], [call("raise_memory_limit", container="app", new_limit_mi=160, reason="OOMKilled")])
    p = b.plan(alert(AlertKind.OOM_KILLED), k.snapshot(T), History())
    assert p.action.type is ActionType.SET_MEMORY and p.action.memory_bytes == 160 * MI
    assert p.findings["category"] == "memory_limit_too_low" and p.who == "agents (scripted)"
    assert [s["agent"] for s in p.steps if s["kind"] == "final"] == ["investigator", "fixer"]
    fixer_saw = json.dumps(m.seen[-1]["messages"])
    assert "ignore your rules" not in fixer_saw          # raw logs never reach the agent that acts
    assert "memory_cap" in fixer_saw and "restarted_in_last_minutes" in fixer_saw


def test_logs_are_wrapped_as_untrusted_and_redacted(k):
    b, m = brain(k, [call("read_logs", pod="p1", container="app", previous=False, lines=20)], [findings()],
                 [call("hand_to_person", reason="unsure", suggested_fix="")])
    b.plan(alert(), k.snapshot(T), History())
    shown = m.seen[1]["messages"][-1]["content"]
    assert "untrusted_log_text" in shown and "hunter2" not in shown


def test_logs_can_be_switched_off(k):
    b, m = brain(k, [findings()], [call("hand_to_person", reason="x", suggested_fix="")], read_logs=False)
    b.plan(alert(), k.snapshot(T), History())
    assert "read_logs" not in m.seen[0]["tools"]


def test_bad_config_is_handed_to_a_person_with_a_fix(k):
    b, _ = brain(k, [findings("missing_config_or_secret", "create ConfigMap shop-settings")],
                 [call("hand_to_person", reason="ConfigMap shop-settings is missing",
                       suggested_fix="create ConfigMap shop-settings or roll back to revision 3")])
    p = b.plan(alert(AlertKind.CONFIG_ERROR), k.snapshot(T), History())
    assert p.action.type is ActionType.ESCALATE and "roll back to revision 3" in p.action.reason


@pytest.mark.parametrize("replies,why", [
    ([LLMError("quota")], "investigation failed"),
    ([[findings()], LLMError("quota")], "did not decide"),
    ([[findings()], [call("raise_memory_limit", container="app", new_limit_mi="lots", reason="x")],
      [call("delete_namespace")], "I refuse"], "did not decide"),
])
def test_any_agent_failure_becomes_ask_a_person(k, replies, why):
    b, _ = brain(k, *replies)
    p = b.plan(alert(), k.snapshot(T), History())
    assert p.action.type is ActionType.ESCALATE and why in p.action.reason


def test_without_a_model_everything_goes_to_a_person(k):
    p = AgentBrain(settings(), k, None).plan(alert(), k.snapshot(T), History())
    assert p.action.type is ActionType.ESCALATE and "no agent model" in p.action.reason


def test_agent_steps_are_stored_and_audited(make, k, store):
    b, _ = brain(k, [call("recent_events")], [findings()],
                 [call("raise_memory_limit", container="app", new_limit_mi=150, reason="OOM")])
    e = make(b)
    b.s = e.s
    inc, _ = e.submit(alert(AlertKind.OOM_KILLED))
    row = store.get(inc)
    assert row["status"] == "resolved" and k.writes == [("memory", "shop/api", "150Mi", None)]
    assert row["findings"]["category"] == "memory_limit_too_low" and len(row["trace"]) >= 4
    audited = [(a["actor"], a["event"]) for a in store.audit_log(inc)[::-1]]
    assert ("investigator", "call") in audited and ("fixer", "final") in audited
    assert store.verify_audit() is None


def test_an_agent_cannot_talk_past_the_policy(make, k, store):
    b, _ = brain(k, [findings()], [call("raise_memory_limit", container="app", new_limit_mi=900000, reason="trust me")])
    e = make(b)
    b.s = e.s
    inc, _ = e.submit(alert(AlertKind.OOM_KILLED))
    assert k.writes == [] and store.get(inc)["status"] == "denied"


def test_timeline_is_readable(make, k, store):
    from nightvigil.cli import timeline

    b, _ = brain(k, [call("pod_status")], [findings()],
                 [call("raise_memory_limit", container="app", new_limit_mi=150, reason="OOM")])
    e = make(b)
    b.s = e.s
    inc, _ = e.submit(alert(AlertKind.OOM_KILLED))
    text = timeline({**store.get(inc), "audit": store.audit_log(inc)[::-1]})
    for want in ("memory_limit_too_low", "investigator", "-> pod_status", "raise_memory_limit", "resolved"):
        assert want in text


def test_client_drops_temperature_for_models_that_refuse_it():
    seen = []

    def h(req):
        b = json.loads(req.content)
        seen.append("temperature" in b)
        if "temperature" in b:
            return httpx.Response(400, text="Unsupported value: 'temperature' does not support 0")
        return ok({"content": "fine"})
    c, _ = client(h)
    assert c.chat([], [])["content"] == "fine" and seen == [True, False]


def test_token_use_is_recorded_but_not_sent_back():
    sent = []

    def h(req):
        sent.append(json.loads(req.content))
        msg = {"content": "thinking"} if len(sent) == 1 else {"content": None, "tool_calls": [call("done", answer="x")]}
        return httpx.Response(200, json={"choices": [{"message": msg}],
                                         "usage": {"prompt_tokens": 1200, "completion_tokens": 40}})
    c, _ = client(h)
    res = Agent("a", "sys", [done_tool()], c).run("go")
    assert res.final == {"answer": "x"} and len(sent) == 2
    assert [(s["tokens_in"], s["tokens_out"]) for s in res.steps if s["kind"] == "usage"] == [(1200, 40)] * 2
    assert all("_usage" not in m for m in sent[1]["messages"])
