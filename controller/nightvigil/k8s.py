"""The only module that talks to Kubernetes, and the only one that can write to it.

Two writes exist: a rolling restart and a memory-limit change. Both carry the resourceVersion the
policy looked at, so if anyone changed the deployment in between, the API server rejects the write.
"""
from __future__ import annotations

import datetime
from typing import Protocol

from .models import Container, Snapshot, Target, parse_bytes

STAMP = "nightvigil.io/incident"
RESTARTED = "nightvigil.io/restarted-at"


class Conflict(Exception):
    """The deployment changed after we looked at it."""


class Ambiguous(Exception):
    """The write may or may not have landed (timeout, connection lost, server error)."""


class Refused(Exception):
    """The API server definitely rejected the request."""


class Cluster(Protocol):
    def snapshot(self, t: Target) -> Snapshot: ...
    def restart(self, snap: Snapshot, container: str, incident: str) -> None: ...
    def set_memory(self, snap: Snapshot, container: str, limit: str, request: str | None, incident: str) -> None: ...
    def logs(self, t: Target, container: str, lines: int = 20) -> str: ...
    def paused(self) -> bool: ...


class KubeCluster:
    def __init__(self, own_namespace: str, control: str = "nightvigil-control", timeout: float = 10.0):
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.core, self.apps, self.custom = client.CoreV1Api(), client.AppsV1Api(), client.CustomObjectsApi()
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

    def snapshot(self, t: Target) -> Snapshot:
        d = self.apps.read_namespaced_deployment(t.deployment, t.namespace, _request_timeout=self.timeout)
        pods = self._pods(t, d)
        restarts = sum(cs.restart_count for p in pods for cs in (p.status.container_statuses or []))
        conts = []
        for c in d.spec.template.spec.containers:
            res = c.resources
            conts.append(Container(name=c.name, limit=(res.limits or {}).get("memory") if res else None,
                                   request=(res.requests or {}).get("memory") if res else None))
        st = d.status
        return Snapshot(
            target=t, uid=d.metadata.uid, resource_version=d.metadata.resource_version,
            annotations=d.metadata.annotations or {}, containers=conts,
            replicas=1 if d.spec.replicas is None else d.spec.replicas, updated=st.updated_replicas or 0,
            available=st.available_replicas or 0, total=st.replicas or 0, generation=d.metadata.generation,
            observed_generation=st.observed_generation or 0, paused=bool(d.spec.paused),
            pods=[p.metadata.name for p in pods], restarts=restarts, percent=self._percent(t, pods),
            template_incident=(d.spec.template.metadata.annotations or {}).get(STAMP))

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
