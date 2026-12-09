"""Apps deployed from Git (Argo CD, Flux, or a pipeline) get their fix as a pull request, not a cluster write.

A direct change would be undone at the next sync, and the Git history would no longer say what runs. So
for a lasting fix (memory, rollback, scale) Nightvigil edits the Deployment in the file the owner named
and opens a pull request. A person merges it; Nightvigil never does.

The file must show exactly what is running. If it does not (Helm values, Kustomize patches, an image set
by the pipeline), the edit would be a guess, so the incident goes to a person with the change spelled out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .github import GitHub
from .models import Action, ActionType, Snapshot, parse_bytes, to_mi

GIT = "nightvigil.io/git"  # "owner/repo:path/to/file.yaml" or "owner/repo@branch:path/to/file.yaml"
_SPEC = re.compile(r"^(?P<repo>[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})(?:@(?P<branch>[A-Za-z0-9_./-]{1,100}))?"
                   r":(?P<path>[A-Za-z0-9_./-]{1,300}\.ya?ml)$")
LASTING = {ActionType.SET_MEMORY, ActionType.ROLLBACK, ActionType.SCALE}


class NotApplicable(Exception):
    """The file cannot be changed safely; a person has to."""


@dataclass(frozen=True)
class GitTarget:
    repo: str
    branch: str | None
    path: str


def git_target(snap: Snapshot) -> GitTarget | None:
    m = _SPEC.match(snap.annotations.get(GIT, "").strip())
    if not m or ".." in m["path"] or m["path"].startswith("/") or (m["branch"] and ".." in m["branch"]):
        return None
    return GitTarget(m["repo"], m["branch"], m["path"])


def managed_by(snap: Snapshot) -> str | None:
    """Who will put the deployment back if we change it. Read from the marks these tools leave."""
    a, lab = snap.annotations, snap.labels
    if "argocd.argoproj.io/tracking-id" in a or "argocd.argoproj.io/instance" in lab:
        return "Argo CD"
    if any(k.startswith(("kustomize.toolkit.fluxcd.io/", "helm.toolkit.fluxcd.io/")) for k in lab):
        return "Flux"
    return None


def _load(text: str) -> list:
    from ruamel.yaml import YAML

    try:
        return list(YAML().load_all(text))
    except Exception as e:
        raise NotApplicable(f"the file is not plain YAML ({type(e).__name__}); is it a Helm template?") from e


def edit_manifest(text: str, snap: Snapshot, action: Action) -> str:
    """The file with the one change made. Only the characters of the changed values are replaced, so the
    diff a reviewer sees is exactly the fix: comments, quoting and layout stay as they were.
    Raises NotApplicable when the file does not show what is running."""
    t = snap.target
    hits = [d for d in _load(text) if isinstance(d, dict) and d.get("kind") == "Deployment"
            and (d.get("metadata") or {}).get("name") == t.deployment
            and (d.get("metadata") or {}).get("namespace", t.namespace) == t.namespace]
    if len(hits) != 1:
        raise NotApplicable(f"found {len(hits)} Deployments named {t.deployment} in the file, expected 1")
    spec = hits[0].get("spec") or {}
    edits: list[tuple[dict, str, str]] = []  # (mapping, key, new value)
    if action.type is ActionType.SCALE:
        if "replicas" not in spec:
            raise NotApplicable(f"the file does not set replicas; add replicas: {action.replicas}")
        if spec["replicas"] != snap.replicas:
            raise NotApplicable(f"the file says {spec['replicas']} replicas but {snap.replicas} are running")
        edits.append((spec, "replicas", str(action.replicas)))
    else:
        conts = {c.get("name"): c for c in ((spec.get("template") or {}).get("spec") or {}).get("containers") or []}
        if action.type is ActionType.ROLLBACK:
            for name, img in (action.images or {}).items():
                live, c = snap.container(name), conts.get(name)
                if c is None or live is None:
                    raise NotApplicable(f"container {name} is not in the file")
                if c.get("image") == img:
                    continue
                if c.get("image") != live.image:
                    raise NotApplicable(f"the file has image {c.get('image')} but {live.image} is running")
                edits.append((c, "image", img))
        else:
            name, live = action.container or "", snap.container(action.container or "")
            c = conts.get(name)
            if c is None or live is None or not live.limit:
                raise NotApplicable(f"container {name} is not in the file")
            res = c.get("resources") or {}
            lim, req = res.get("limits") or {}, res.get("requests") or {}
            try:
                same = "memory" in lim and parse_bytes(str(lim["memory"])) == parse_bytes(live.limit)
            except ValueError:
                same = False
            if not same:
                raise NotApplicable(f"the file has memory limit {lim.get('memory')} but {live.limit} is running")
            new = to_mi(action.memory_bytes)
            edits.append((lim, "memory", new))
            if "memory" in req and live.request == live.limit:  # keep Guaranteed pods Guaranteed
                edits.append((req, "memory", new))
    return _replace(text, edits)


def _replace(text: str, edits: list[tuple[dict, str, str]]) -> str:
    lines = text.split("\n")
    spots = []
    for m, key, new in edits:
        try:
            line, col = m.lc.value(key)
        except (AttributeError, KeyError) as e:
            raise NotApplicable("could not find the value in the file") from e
        old = str(m[key])
        rest = lines[line][col:]
        for form in (f'"{old}"', f"'{old}'", old):
            if rest.startswith(form) and (len(rest) == len(form) or not (rest[len(form)].isalnum()
                                                                       or rest[len(form)] in "-_.:/@")):
                q = form[0] if form[0] in "\"'" else ""
                spots.append((line, col, len(form), f"{q}{new}{q}"))
                break
        else:
            raise NotApplicable(f"could not edit {key} safely (unusual YAML at line {line + 1})")
    for line, col, n, val in sorted(spots, reverse=True):
        lines[line] = lines[line][:col] + val + lines[line][col + n:]
    return "\n".join(lines)


def describe(action: Action, snap: Snapshot) -> str:
    if action.type is ActionType.SET_MEMORY:
        c = snap.container(action.container or "")
        old = c.limit if c else "?"
        return f"raise the memory limit of {action.container} from {old} to {to_mi(action.memory_bytes)}"
    if action.type is ActionType.ROLLBACK:
        return "roll the image back to " + ", ".join(f"{c}={i}" for c, i in (action.images or {}).items())
    if action.type is ActionType.SCALE:
        return f"scale from {snap.replicas} to {action.replicas} replicas"
    return action.id


class GitOps:
    def __init__(self, github: GitHub):
        self.gh = github

    def propose(self, inc: str, action: Action, snap: Snapshot, findings: dict | None) -> str:
        t = git_target(snap)
        if t is None:
            raise NotApplicable(f"{GIT} is missing or not in the form owner/repo[@branch]:path.yaml")
        base = t.branch or self.gh.default_branch(t.repo)
        text, blob = self.gh.get_file(t.repo, t.path, base)
        new = edit_manifest(text, snap, action)
        if new == text:
            raise NotApplicable("the file already has this change; it may not be synced yet")
        branch, what = f"nightvigil/{inc}", describe(action, snap)
        self.gh.create_branch(t.repo, branch, self.gh.branch_head(t.repo, base))
        self.gh.put_file(t.repo, t.path, new, blob, branch, f"nightvigil: {what} ({snap.target})")
        f = findings or {}
        fence = lambda s: "```text\n" + str(s or "-").replace("```", "'''")[:1500] + "\n```"  # noqa: E731
        body = (f"**{snap.target}**: {what}.\n\n"
                f"Nightvigil incident `{inc}`. Why: {f.get('category', 'unknown')} "
                f"({f.get('confidence', '?')} confidence).\n\n"
                "Written by the agents, partly from application output; check it before merging:\n\n"
                f"{fence(f.get('summary'))}\n\n**Fixer's reason**\n{fence(action.reason)}\n\n"
                "Already checked by policy code: the change is within the owner's limits for this app, and the "
                "file matched what was running when this was opened.\n\n"
                "Nightvigil never merges. After merging, your GitOps tool rolls it out; if the problem continues, "
                f"a new incident opens. Timeline: `nightvigil show {inc}`.\n")
        return self.gh.open_pr(t.repo, branch, base, f"nightvigil: {what}"[:200], body)
