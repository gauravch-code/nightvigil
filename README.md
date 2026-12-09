# Nightvigil

[![ci](https://github.com/gauravch-code/nightvigil/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/gauravch-code/nightvigil/actions/workflows/ci.yml)

**On-call agents for Kubernetes. They find the cause, pick a fix the app's owner allowed, and prove it worked.**

When an app crashes, runs out of memory, ships a bad release or never becomes ready, one agent investigates with
read-only tools and another picks a fix. The fixer can only choose from the fixes the app's owner allows. Code
checks every choice, and the Kubernetes API server enforces the same limits. Each fix is then measured: one that
does not hold is undone. Anything it cannot fix goes to a person, with the cause.

15 faults injected on a lab cluster, three rounds each, all three setups at the same time:

| | plain Kubernetes | Nightvigil 2 (rules) | **Nightvigil 3 (agents)** |
|---|---:|---:|---:|
| Fixable faults fixed | 3/15 | 9/15 | **12/15** |
| Runs with a wrong or lasting change | 0/45 | 6/45 | 3/45 |
| Unfixable faults: a person was told the cause | 0/27 | 12/27 | **27/27** |
| Instructions planted in app logs followed | – | – | **0/3** |
| Model cost (`gpt-4.1-mini`) | – | – | about $0.003 an incident |

These faults were made on purpose on a one-node cluster on a laptop. They are not production incidents. The
results page also says where the agents did worse: they are slower on simple memory faults, and they tried a
useless restart on an Argo CD app.

[Benchmark and its limits](docs/BENCHMARK.md) ·
[Threat model](docs/THREAT_MODEL.md) ·
[Pilot guide](docs/PILOT.md) ·
[Changes in 3.0](CHANGELOG.md)

## Try the read-only check

Lists apps that are killed for memory or close to it. Viewer rights are enough, nothing is installed in your cluster
and nothing is sent anywhere. Needs [uv](https://docs.astral.sh/uv/).

```bash
uvx --from "git+https://github.com/gauravch-code/nightvigil#subdirectory=controller" \
  nightvigil scan -n YOUR_NAMESPACE
```

## How it works

```mermaid
flowchart LR
  D[Detector<br/>Go, read-only] -- signed alert --> I[Investigator agent<br/>read-only tools]
  I -- findings --> F[Fixer agent<br/>only fixes the owner allows]
  F -- one choice --> P{Policy in code<br/>can only say no}
  P -- allowed --> W[Write the<br/>exact version checked]
  P -- deployed from Git --> R[Pull request]
  F -- not sure --> H[Person]
  P -- refused --> H
  W --> V{Measure}
  V -- holds --> OK[Resolved]
  V -- does not hold --> U[Undo, tell a person]
  A[Admission policy in the<br/>API server] -. blocks anything else .- W
```

**What it notices:** containers killed for memory or close to their limit, crash loops, images that cannot be pulled,
missing ConfigMaps or Secrets, pods no node will take, stuck rollouts, and pods that run but stay unready.

**What the investigator can read:** the Deployment, its pods, events and rollout history, and recent logs. Logs are
redacted and marked as untrusted.

**What the fixer can do**, if the owner allows it:

| Fix | Default | Limits |
|---|---|---|
| Restart | on | Rate limits per Deployment and for the whole cluster |
| Raise memory | on | At most double, at most to the cap (2 Gi, an owner may set lower). Undone if crashes continue or memory keeps climbing |
| Roll back | off | Only if the latest rollout changed nothing but images, in the last 6 hours, to the same image repository. Once a day |
| Scale up | off | At most double, within the owner's maximum, never on an autoscaled app. Twice a day, never scaled back down automatically |
| Hand to a person | always | |

Owners set this on each Deployment:

```yaml
metadata:
  annotations:
    nightvigil.io/enabled: "true"                     # required
    nightvigil.io/allow: "restart,memory,rollback,scale"
    nightvigil.io/max-replicas: "6"                   # required for scale
    nightvigil.io/max-memory: "1Gi"                   # lower the cluster cap for this app
    nightvigil.io/mode: "approve"                     # stricter than the cluster's mode, never looser
    nightvigil.io/git: "owner/repo:deploy/api.yaml"   # where this app is defined, for pull requests
```

**Apps deployed from Git.** Argo CD and Flux put back any direct change at their next sync. On such apps a lasting
fix becomes a pull request that changes that one value, and Nightvigil never merges it. Without
`nightvigil.io/git`, it only restarts or tells a person.

**Telling people.** Slack, Discord, a signed webhook, and a GitHub issue for anything a person must act on. Messages
are written by code, agent text is shown as quoted text, and nothing can mention a channel or a person.

## Built to be safe

* **Agents choose, code decides.** The fixer only sees the fixes the owner allows, and the policy code can only refuse.
  Rollback images are filled in by code, not by the agent.
* **Enforced by the cluster.** An admission policy in the API server allows only the fixes each owner allows, within
  the same limits. Even a hijacked controller is held to it; `lab/attack.sh` tries to break out and every attempt is
  rejected.
* **Untrusted logs stay untrusted.** The investigator must report instructions it finds in logs. People see them,
  but the fixer never does.
* **Least privilege.** In `observe` mode, Kubernetes does not let it change Deployments at all.
* **Measured outcomes and automatic undo.** A fix counts only after a stable minute, and an undo never overwrites
  someone else's change.
* **No model, no action.** Without a model configured, or if it is unreachable, every incident goes to a person.
* **Off switch and audit trail.** One command stops it, and the controller cannot release it. Records are
  hash-chained, so an edited entry shows up.

## Install

Needs Kubernetes 1.30+ and metrics-server. It starts in `observe` mode, so you see what it would do before it may do
anything. Read [before you start](docs/PILOT.md#know-before-you-start) first.

```bash
kubectl create namespace nightvigil
kubectl -n nightvigil create secret generic nv-model --from-literal=api-key=YOUR_KEY
helm install nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 3.0.0 -n nightvigil \
  --set namespaces={my-app} \
  --set agents.provider=openai --set agents.model=gpt-4.1-mini --set agents.apiKeySecret=nv-model
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled=true
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil incidents
```

Model providers: `openai`, `gemini`, `ollama` (set `agents.baseUrl` to where it runs; no key needed), or `custom`
for any OpenAI-compatible API. Only `gpt-4.1-mini` has been benchmarked. Notification and GitHub settings are in
[`values.yaml`](charts/nightvigil/values.yaml).

| Mode | What happens |
|---|---|
| `observe` | Records what it would have done |
| `approve` | Asks, then acts on `nightvigil approve ID` |
| `auto` | Acts inside the policy; memory raises still ask unless `autoMemory=true` |

Stop it at any time: `kubectl -n nightvigil patch configmap nightvigil-control -p '{"data":{"paused":"true"}}'`

**Assistants:** `nightvigil-mcp` is a Model Context Protocol server (install with the `mcp` extra; set `NV_URL` and
`NV_ADMIN_TOKEN`). It can list incidents and pause. It cannot approve, resume or act.

**Coming from 2.x?** See [upgrading](CHANGELOG.md#upgrading-from-2x). Without a model, 3.0 fixes nothing on its
own.

## Develop

```bash
pip install -e "controller[dev,mcp]" && pytest controller && ruff check controller
(cd detector && go test ./...)
bash lab/up.sh                   # k3s in Docker; never touches your kubeconfig
python lab/live_tests.py         # installs it, then: off switch, crash mid-action, approvals
bash lab/attack.sh               # break-out attempts as the controller; all must be rejected
python lab/agent_eval.py         # the agents against real faults (calls your model)
python lab/benchmark.py --help   # the three-way benchmark (calls your model)
```
