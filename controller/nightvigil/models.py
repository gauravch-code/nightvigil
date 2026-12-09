"""Data types shared by the policy, engine and API. No I/O here."""
from __future__ import annotations

import re
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MI = 2**20
_UNITS = {"": 1, "m": 1e-3, "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12,
          "Ki": 2**10, "Mi": MI, "Gi": 2**30, "Ti": 2**40}
_QTY = re.compile(r"^(\d+(?:\.\d+)?)(m|k|M|G|T|Ki|Mi|Gi|Ti)?$")
NAME = r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$"


def parse_bytes(q: str) -> int:
    """Kubernetes memory quantity -> bytes. Raises ValueError instead of guessing."""
    m = _QTY.match(str(q).strip())
    if not m:
        raise ValueError(f"not a memory quantity: {q!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2) or ""])


def to_mi(n: int) -> str:
    return f"{n // MI}Mi"


class Target(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    namespace: str = Field(pattern=NAME)
    deployment: str = Field(pattern=NAME)

    def __str__(self) -> str:
        return f"{self.namespace}/{self.deployment}"


class AlertKind(str, Enum):
    MEMORY_PRESSURE = "memory_pressure"  # working set above the threshold, still running
    OOM_KILLED = "oom_killed"            # the kernel killed a container
    CRASH_LOOP = "crash_loop"            # crashing for a reason that is not memory
    IMAGE_PULL = "image_pull"            # the image cannot be pulled
    CONFIG_ERROR = "config_error"        # the container cannot be created (missing ConfigMap, Secret, key...)
    UNSCHEDULABLE = "unschedulable"      # no node will take the pod
    ROLLOUT_STUCK = "rollout_stuck"      # the deployment passed its progress deadline
    NOT_READY = "not_ready"              # pods run but stay unready (readiness probe failing)


MEMORY_KINDS = {AlertKind.MEMORY_PRESSURE, AlertKind.OOM_KILLED}


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Target
    container: str = Field(pattern=NAME)
    kind: AlertKind
    percent: float | None = Field(default=None, ge=0, le=100000)
    reason: str | None = Field(default=None, pattern=r"^[A-Za-z]{1,60}$")  # Kubernetes' own reason word


class ActionType(str, Enum):
    RESTART = "restart"
    SET_MEMORY = "set_memory"
    ROLLBACK = "rollback"  # put the images of the previous revision back
    SCALE = "scale"        # add replicas
    ESCALATE = "escalate"  # hand over to a person; never touches the cluster


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: ActionType
    container: str | None = None
    memory_bytes: int | None = None
    replicas: int | None = None
    images: dict[str, str] | None = None  # container -> image, for a rollback
    reason: str = ""

    @property
    def id(self) -> str:
        if self.memory_bytes:
            return f"{self.type.value}:{to_mi(self.memory_bytes)}"
        if self.replicas:
            return f"{self.type.value}:{self.replicas}"
        if self.images:
            return f"{self.type.value}:" + ",".join(f"{c}={i}" for c, i in sorted(self.images.items()))
        return self.type.value


class Container(BaseModel):
    name: str
    limit: str | None = None
    request: str | None = None
    image: str | None = None

    @property
    def limit_bytes(self) -> int | None:
        return parse_bytes(self.limit) if self.limit else None


class Revision(BaseModel):
    """The revision before the current one, as a rollback would restore it."""
    number: int
    images: dict[str, str]
    image_only: bool        # differs from the current pod template only in images
    current_age_s: int      # how long ago the current revision was rolled out
    ready: int = 0          # pods of that revision still ready: a stuck rollout leaves the old version serving


def repository(image: str) -> str:
    """registry/name:tag@digest -> registry/name. Matches what the admission policy computes."""
    base = image.split("@")[0]
    colon = base.rfind(":")
    return base[:colon] if colon > base.rfind("/") else base


class Snapshot(BaseModel):
    """Everything the policy may look at, read in one go."""
    target: Target
    uid: str
    resource_version: str
    annotations: dict[str, str] = {}
    labels: dict[str, str] = {}
    containers: list[Container]
    replicas: int
    updated: int
    available: int
    total: int
    generation: int
    observed_generation: int
    paused: bool = False
    pods: list[str] = []
    template_incident: str | None = None  # incident id stamped by our last change
    restarts: int = 0                # container restarts summed over the current pods
    percent: dict[str, float] = {}   # container -> highest memory % over pods (missing = no metrics)
    # read only when deciding and right before acting (snapshot(full=True)); None = not read
    previous: Revision | None = None
    autoscaled: bool | None = None   # a HorizontalPodAutoscaler manages the replica count

    def container(self, name: str) -> Container | None:
        return next((c for c in self.containers if c.name == name), None)

    @property
    def rolled_out(self) -> bool:
        return (self.observed_generation >= self.generation and self.updated >= self.replicas
                and self.total <= self.replicas and self.available >= self.replicas)


class Decision(BaseModel):
    verdict: Literal["allow", "approve", "deny", "observe", "propose"]
    reasons: list[str]


class Status(str, Enum):
    OPEN = "open"
    INVESTIGATING = "investigating"  # the agents are looking
    OBSERVED = "observed"           # shadow mode: would have acted
    PROPOSED = "proposed"           # deployed from Git: a pull request was opened instead of acting
    DENIED = "denied"
    AWAITING = "awaiting_approval"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    RESOLVED = "resolved"           # verified healthy, not assumed
    ROLLED_BACK = "rolled_back"     # the fix did not work and was undone
    FAILED = "failed"
    UNKNOWN = "unknown"             # we cannot tell; a person must look
    ESCALATED = "escalated"
    EXPIRED = "expired"
    REJECTED = "rejected"


ACTIVE = {Status.OPEN, Status.INVESTIGATING, Status.AWAITING, Status.EXECUTING, Status.VERIFYING}
# after these, repeated alerts join the old incident for the quiet period instead of running the agents again
NEEDS_PERSON = {Status.ESCALATED, Status.ROLLED_BACK, Status.UNKNOWN, Status.REJECTED, Status.OBSERVED,
                Status.PROPOSED, Status.DENIED, Status.FAILED}
