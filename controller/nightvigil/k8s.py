"""The only module that talks to Kubernetes, and the only one that can write to it.

Four writes exist: a rolling restart, a memory-limit change, an image rollback and a scale-up. Each
carries the resourceVersion the policy looked at, so if anyone changed the deployment in between, the
API server rejects the write. The admission policy in the chart limits them again, outside this code.
"""
from __future__ import annotations

import datetime
import re
from typing import Protocol

from .models import Container, Revision, Snapshot, Target, parse_bytes
from .redact import redact

STAMP = "nightvigil.io/incident"
RESTARTED = "nightvigil.io/restarted-at"


class Conflict(Exception):
    """The deployment changed after we looked at it."""


class Ambiguous(Exception):
    """The write may or may not have landed (timeout, connection lost, server error)."""


class Refused(Exception):
    """The API server definitely rejected the request."""


class Cluster(Protocol):
    def snapshot(self, t: Target, full: bool = False) -> Snapshot: ...
    def restart(self, snap: Snapshot, container: str, incident: str) -> None: ...
    def set_memory(self, snap: Snapshot, container: str, limit: str, request: str | None, incident: str) -> None: ...
    def rollback(self, snap: Snapshot, images: dict[str, str], incident: str) -> None: ...
    def scale(self, snap: Snapshot, replicas: int, incident: str) -> None: ...
    def logs(self, t: Target, container: str, lines: int = 20) -> str: ...
    def paused(self) -> bool: ...
    # read-only views for the investigating agent; each is limited to the target's own objects
    def describe(self, t: Target) -> dict: ...
    def pod_states(self, t: Target) -> list[dict]: ...
    def events(self, t: Target, limit: int = 25) -> list[dict]: ...
    def pod_logs(self, t: Target, pod: str, container: str, previous: bool, tail: int) -> str: ...
    def rollout_history(self, t: Target) -> dict: ...


class KubeCluster:
    def __init__(self, own_namespace: str, control: str = "nightvigil-control", timeout: float = 10.0):
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.core, self.apps, self.custom = client.CoreV1Api(), client.AppsV1Api(), client.CustomObjectsApi()
        self.hpa = client.AutoscalingV2Api()
        self.ns, self.control, self.timeout = own_namespace, control, timeout
        self.ApiException = client.ApiException

    # ---------------------------------------------------------------- reads
    def paused(self) -> bool:
        """Kill switch. Unreadable means paused: without a working off switch, nothing runs."""
        try:
            cm = self.core.read_namespaced_config_map(self.control, self.ns, _request_timeout=self.timeout)
        except Exception:
            return True
        return (cm.data or {}).get("paused", "true") != "false"

    def _pods(self, t: Target, dep):
        sel = dep.spec.selector
        if sel.match_expressions:
            raise ValueError("selectors with matchExpressions are not supported")
        label = ",".join(f"{k}={v}" for k, v in (sel.match_labels or {}).items())
        pods = self.core.list_namespaced_pod(t.namespace, label_selector=label, _request_timeout=self.timeout).items
        return [p for p in pods if p.metadata.deletion_timestamp is None and p.status.phase in ("Running", "Pending")]

    def snapshot(self, t: Target, full: bool = False) -> Snapshot:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        pods = self._pods(t, d)
        restarts = sum(cs.restart_count for p in pods for cs in (p.status.container_statuses or []))
        conts = []
        for c in d.spec.template.spec.containers:
            res = c.resources
            conts.append(Container(name=c.name, limit=(res.limits or {}).get("memory") if res else None,
                                   request=(res.requests or {}).get("memory") if res else None, image=c.image))
        st = d.status
        return Snapshot(
            target=t, uid=d.metadata.uid, resource_version=d.metadata.resource_version,
            annotations=d.metadata.annotations or {}, labels=d.metadata.labels or {}, containers=conts,
            replicas=1 if d.spec.replicas is None else d.spec.replicas, updated=st.updated_replicas or 0,
            available=st.available_replicas or 0, total=st.replicas or 0, generation=d.metadata.generation,
            observed_generation=st.observed_generation or 0, paused=bool(d.spec.paused),
            pods=[p.metadata.name for p in pods], restarts=restarts, percent=self._percent(t, pods),
            template_incident=(d.spec.template.metadata.annotations or {}).get(STAMP),
            previous=self._previous(t, d) if full else None, autoscaled=self._autoscaled(t) if full else None)

    def _previous(self, t: Target, d) -> Revision | None:
        rss = sorted(self._replicasets(t, d), key=_revision)
        if len(rss) < 2:
            return None
        cur, prev = rss[-1], rss[-2]
        changes = template_diff(prev.spec.template, d.spec.template)
        age = datetime.datetime.now(datetime.UTC) - cur.metadata.creation_timestamp
        return Revision(number=_revision(prev), images={c.name: c.image for c in prev.spec.template.spec.containers},
                        image_only=all(_IMAGE_LINE.match(x) for x in changes), current_age_s=int(age.total_seconds()),
                        ready=prev.status.ready_replicas or 0)

    def _autoscaled(self, t: Target) -> bool | None:
        try:
            hpas = self.hpa.list_namespaced_horizontal_pod_autoscaler(t.namespace, _request_timeout=self.timeout).items
        except Exception:
            return None  # unknown; scaling stays off
        return any(h.spec.scale_target_ref.kind == "Deployment" and h.spec.scale_target_ref.name == t.deployment
                   for h in hpas)

    def _percent(self, t: Target, pods) -> dict[str, float]:
        """Highest memory use per container, as % of the limit the *pod* really has. Missing data stays missing."""
        limits: dict[tuple[str, str], int] = {}
        for p in pods:
            for c in p.spec.containers:
                lim = (c.resources.limits or {}).get("memory") if c.resources else None
                if lim:
                    limits[(p.metadata.name, c.name)] = parse_bytes(lim)
        try:
            items = self.custom.list_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", t.namespace, "pods", _request_timeout=self.timeout)["items"]
        except Exception:
            return {}
        out: dict[str, float] = {}
        for it in items:
            for c in it["containers"]:
                lim = limits.get((it["metadata"]["name"], c["name"]))
                if lim:
                    pct = parse_bytes(c["usage"]["memory"]) / lim * 100
                    out[c["name"]] = max(out.get(c["name"], 0.0), pct)
        return out

    def logs(self, t: Target, container: str, lines: int = 20) -> str:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        pods = self._pods(t, d)
        if not pods:
            return ""
        return self.core.read_namespaced_pod_log(pods[0].metadata.name, t.namespace, container=container,
                                                 tail_lines=lines, limit_bytes=8192, _request_timeout=self.timeout)

    # ---------------------------------------------------------------- investigation (read-only)
    def _all_pods(self, t: Target, dep):
        sel = dep.spec.selector
        label = ",".join(f"{k}={v}" for k, v in (sel.match_labels or {}).items())
        return self.core.list_namespaced_pod(t.namespace, label_selector=label, _request_timeout=self.timeout).items

    def describe(self, t: Target) -> dict:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        st, spec = d.status, d.spec.template.spec
        return {
            "name": t.deployment, "namespace": t.namespace,
            "revision": (d.metadata.annotations or {}).get("deployment.kubernetes.io/revision"),
            "replicas": {"wanted": d.spec.replicas, "ready": st.ready_replicas or 0,
                         "updated": st.updated_replicas or 0, "available": st.available_replicas or 0,
                         "unavailable": st.unavailable_replicas or 0},
            "rollout_paused": bool(d.spec.paused),
            "conditions": [_cond(c) for c in st.conditions or []],
            "containers": [_container(c) for c in spec.containers],
            "init_containers": [_container(c) for c in spec.init_containers or []],
            "volumes": [_volume(v) for v in spec.volumes or []],
            "node_selector": spec.node_selector or {},
            "tolerations": len(spec.tolerations or []),
            "nightvigil_annotations": {k: v for k, v in (d.metadata.annotations or {}).items()
                                       if k.startswith("nightvigil.io/")},
        }

    def pod_states(self, t: Target) -> list[dict]:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        now = datetime.datetime.now(datetime.UTC)
        out = []
        for p in self._all_pods(t, d)[:20]:
            created = p.metadata.creation_timestamp
            out.append({
                "pod": p.metadata.name, "phase": p.status.phase, "node": p.spec.node_name,
                "age_s": int((now - created).total_seconds()) if created else None,
                "deleting": p.metadata.deletion_timestamp is not None,
                "problems": [_cond(c) for c in p.status.conditions or [] if c.status != "True"],
                "containers": [_cstatus(cs) for cs in p.status.container_statuses or []],
                "init_containers": [_cstatus(cs) for cs in p.status.init_container_statuses or []],
            })
        return out

    def events(self, t: Target, limit: int = 25) -> list[dict]:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        names = {t.deployment} | {p.metadata.name for p in self._all_pods(t, d)}
        names |= {r.metadata.name for r in self._replicasets(t, d)}
        evs = self.core.list_namespaced_event(t.namespace, _request_timeout=self.timeout).items
        now = datetime.datetime.now(datetime.UTC)
        mine = [e for e in evs if e.involved_object and e.involved_object.name in names]

        def when(e):
            return e.last_timestamp or e.event_time or e.first_timestamp or e.metadata.creation_timestamp

        mine.sort(key=lambda e: when(e) or now)
        return [{"type": e.type, "reason": e.reason, "object": f"{e.involved_object.kind}/{e.involved_object.name}",
                 "message": redact((e.message or "")[:400]), "count": e.count or 1,
                 "seconds_ago": int((now - when(e)).total_seconds()) if when(e) else None} for e in mine[-limit:]]

    def pod_logs(self, t: Target, pod: str, container: str, previous: bool, tail: int) -> str:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        if pod not in {p.metadata.name for p in self._all_pods(t, d)}:
            raise ValueError(f"pod {pod} does not belong to {t}")
        try:
            text = self.core.read_namespaced_pod_log(pod, t.namespace, container=container, previous=previous,
                                                     tail_lines=tail, limit_bytes=16384,
                                                     _request_timeout=self.timeout)
        except self.ApiException as e:
            return f"(no logs: {e.status} {e.reason})"
        return redact(text or "")

    def _replicasets(self, t: Target, dep):
        rs = self.apps.list_namespaced_replica_set(t.namespace, _request_timeout=self.timeout).items
        return [r for r in rs if any(o.uid == dep.metadata.uid for o in r.metadata.owner_references or [])]

    def rollout_history(self, t: Target) -> dict:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        rss = sorted(self._replicasets(t, d), key=_revision)
        now = datetime.datetime.now(datetime.UTC)
        revs = [{"revision": _revision(r),
                 "created_s_ago": int((now - r.metadata.creation_timestamp).total_seconds()),
                 "replicas": r.status.replicas or 0, "ready": r.status.ready_replicas or 0,
                 "images": [c.image for c in r.spec.template.spec.containers]} for r in rss[-6:]]
        change = template_diff(rss[-2].spec.template, rss[-1].spec.template) if len(rss) >= 2 else []
        return {"revisions": revs, "what_changed_in_latest_revision": change}

    # ---------------------------------------------------------------- writes
    def restart(self, snap: Snapshot, container: str, incident: str) -> None:
        now = datetime.datetime.now(datetime.UTC).isoformat()
        self._patch(snap, {"template": {"metadata": {"annotations": {RESTARTED: now, STAMP: incident}}}})

    def set_memory(self, snap: Snapshot, container: str, limit: str, request: str | None, incident: str) -> None:
        res: dict = {"limits": {"memory": limit}}
        if request:
            res["requests"] = {"memory": request}
        self._patch(snap, {"template": {"metadata": {"annotations": {STAMP: incident}},
                                        "spec": {"containers": [{"name": container, "resources": res}]}}})

    def rollback(self, snap: Snapshot, images: dict[str, str], incident: str) -> None:
        self._patch(snap, {"template": {"metadata": {"annotations": {STAMP: incident}},
                                        "spec": {"containers": [{"name": c, "image": i} for c, i in images.items()]}}})

    def scale(self, snap: Snapshot, replicas: int, incident: str) -> None:
        # the pod template is left alone (a stamp there would restart every pod), so the replica count and
        # generation are what tell our change apart from anyone else's
        self._patch(snap, {"replicas": replicas})

    def _patch(self, snap: Snapshot, spec: dict) -> None:
        body = {"metadata": {"resourceVersion": snap.resource_version, "uid": snap.uid}, "spec": spec}
        try:
            self.apps.patch_namespaced_deployment(snap.target.deployment, snap.target.namespace, body,
                                                  field_manager="nightvigil", _request_timeout=self.timeout)
        except self.ApiException as e:
            if e.status == 409:
                raise Conflict(str(e.reason)) from e
            if e.status and 400 <= e.status < 500:
                raise Refused(f"{e.status} {e.reason}: {str(e.body)[:300]}") from e
            raise Ambiguous(f"{e.status} {e.reason}") from e
        except Exception as e:
            raise Ambiguous(f"{type(e).__name__}: {e}") from e


_IMAGE_LINE = re.compile(r"^[^:]+: image \S+ -> \S+$")


def _revision(rs) -> int:
    try:
        return int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", 0))
    except ValueError:
        return 0


# ---------------------------------------------------------------- compact views for the agent
def _cond(c) -> dict:
    out = {"type": c.type, "status": c.status}
    if c.reason:
        out["reason"] = c.reason
    if c.message:
        out["message"] = redact(c.message[:300])
    return out


def _probe(p) -> dict | None:
    if p is None:
        return None
    how = ("http " + str(p.http_get.path) + " port " + str(p.http_get.port)) if p.http_get else \
        ("tcp port " + str(p.tcp_socket.port)) if p.tcp_socket else ("exec" if p._exec else "grpc")
    return {"check": how, "initial_delay_s": p.initial_delay_seconds or 0, "period_s": p.period_seconds or 10,
            "timeout_s": p.timeout_seconds or 1, "failure_threshold": p.failure_threshold or 3}


def _container(c) -> dict:
    res = c.resources
    return {
        "name": c.name, "image": c.image,
        "command": redact(" ".join(c.command or []))[:300] or None,
        "args": redact(" ".join(c.args or []))[:300] or None,
        "limits": dict(res.limits or {}) if res else {}, "requests": dict(res.requests or {}) if res else {},
        # values can hold secrets; names and sources are enough to spot a missing or renamed setting
        "env": [{"name": e.name, "from": _env_source(e)} for e in c.env or []][:40],
        "env_from": [("configmap " + f.config_map_ref.name) if f.config_map_ref else ("secret " + f.secret_ref.name)
                     for f in c.env_from or [] if f.config_map_ref or f.secret_ref],
        "liveness": _probe(c.liveness_probe), "readiness": _probe(c.readiness_probe),
        "startup": _probe(c.startup_probe),
        "ports": [p.container_port for p in c.ports or []],
    }


def _env_source(e) -> str:
    v = e.value_from
    if v is None:
        return "literal"
    if v.config_map_key_ref:
        return f"configmap {v.config_map_key_ref.name}/{v.config_map_key_ref.key}"
    if v.secret_key_ref:
        return f"secret {v.secret_key_ref.name}/{v.secret_key_ref.key}"
    return "field"


def _volume(v) -> dict:
    for kind in ("config_map", "secret", "persistent_volume_claim", "empty_dir", "host_path", "projected"):
        src = getattr(v, kind, None)
        if src is not None:
            ref = getattr(src, "name", None) or getattr(src, "secret_name", None) or getattr(src, "claim_name", None)
            return {"name": v.name, "kind": kind, "ref": ref}
    return {"name": v.name, "kind": "other"}


def _cstatus(cs) -> dict:
    def state(s):
        if s is None:
            return None
        if s.waiting:
            return {"waiting": s.waiting.reason, "message": redact((s.waiting.message or "")[:300]) or None}
        if s.terminated:
            t = s.terminated
            return {"terminated": t.reason, "exit_code": t.exit_code,
                    "message": redact((t.message or "")[:300]) or None,
                    "finished": t.finished_at.isoformat() if t.finished_at else None}
        return {"running": True}

    return {"name": cs.name, "ready": cs.ready, "restarts": cs.restart_count, "image": cs.image,
            "now": state(cs.state), "last": state(cs.last_state)}


def template_diff(old, new) -> list[str]:
    """What a person would want to know changed between two pod templates. Never shows env values."""
    out: list[str] = []
    a = {c.name: c for c in old.spec.containers}
    b = {c.name: c for c in new.spec.containers}
    for name in sorted(set(a) | set(b)):
        if name not in a:
            out.append(f"container {name} added")
            continue
        if name not in b:
            out.append(f"container {name} removed")
            continue
        x, y = a[name], b[name]
        if x.image != y.image:
            out.append(f"{name}: image {x.image} -> {y.image}")
        if (x.command, x.args) != (y.command, y.args):
            out.append(f"{name}: command or arguments changed")
        xe = {e.name: (e.value, str(e.value_from)) for e in x.env or []}
        ye = {e.name: (e.value, str(e.value_from)) for e in y.env or []}
        for k in sorted(set(xe) | set(ye)):
            if k not in xe:
                out.append(f"{name}: env {k} added")
            elif k not in ye:
                out.append(f"{name}: env {k} removed")
            elif xe[k] != ye[k]:
                out.append(f"{name}: env {k} value changed")
        if str(x.env_from) != str(y.env_from):
            out.append(f"{name}: envFrom changed")
        xr, yr = x.resources, y.resources
        for part in ("limits", "requests"):
            p, q = getattr(xr, part, None) or {}, getattr(yr, part, None) or {}
            if p != q:
                out.append(f"{name}: {part} {dict(p)} -> {dict(q)}")
        for pr in ("liveness_probe", "readiness_probe", "startup_probe"):
            if str(getattr(x, pr)) != str(getattr(y, pr)):
                out.append(f"{name}: {pr.replace('_', ' ')} changed")
    if str(old.spec.volumes) != str(new.spec.volumes):
        out.append("volumes changed")
    ann = lambda t: {k: v for k, v in (t.metadata.annotations or {}).items()  # noqa: E731
                     if not k.startswith(("nightvigil.io/", "kubectl.kubernetes.io/restartedAt"))}
    if ann(old) != ann(new):
        out.append("pod annotations changed")
    if not out:
        out.append("no change to the pod template other than a restart")
    return out
