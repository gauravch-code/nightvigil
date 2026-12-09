# Nightvigil

[![ci](https://github.com/gauravch-code/Agentic-SRE-Pipeline/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/gauravch-code/Agentic-SRE-Pipeline/actions/workflows/ci.yml)

**Fixes Kubernetes memory problems, then proves the fix worked.**

It restarts a Deployment or raises its memory limit, only inside limits set in code. Then it measures for a minute,
undoes a raise that did not help, and asks a person when it is not sure.

| In the fault-injection lab | |
|---|---|
| App with a memory limit set too small | **95.8% up**, against 0% on plain Kubernetes |
| App whose cache outgrew its limit | **96.3% up**, against 10.9% |
| Time to a verified fix, those two faults | 83–113 seconds |
| Break-out attempts blocked by the API server | 28 of 28 |

[Results](https://gauravch-code.github.io/Agentic-SRE-Pipeline/) ·
[Full numbers and method](docs/RESULTS.md) ·
[Threat model](docs/THREAT_MODEL.md) ·
[Pilot guide](docs/PILOT.md)

## Try the read-only check

Lists apps that are killed for memory or close to it. Viewer rights are enough, nothing is installed in your cluster
and nothing is sent anywhere. Needs [uv](https://docs.astral.sh/uv/).

```bash
uvx --from "git+https://github.com/gauravch-code/Agentic-SRE-Pipeline#subdirectory=controller" \
  nightvigil scan -n YOUR_NAMESPACE
```

## What it does

```mermaid
flowchart LR
  D[Detector<br/>Go, read-only] -- signed alert --> P[Policy<br/>allowed options only]
  P --> L[Planner<br/>rules, or a model]
  L -- picks one option --> C{Policy check,<br/>repeated at write time}
  C -- not sure --> H[Person]
  C -- allowed --> W[Write<br/>exact version it checked]
  W --> V{Measure for 60 s}
  V -- healthy --> R[Resolved]
  V -- still crashing --> U[Undo, ask a person]
  A[Admission policy in the<br/>API server] -. blocks anything else .- W
```

| Signal | What it may do |
|---|---|
| Memory stays above 85% of the limit | Restart once. If it comes back within 15 minutes, raise the limit |
| Killed for memory twice in 10 minutes | Raise the limit, at most double, at most to the cap, once a day |
| Crashing for another reason | Nothing. Ask a person |

A model is optional and off by default. If you turn it on, it can only choose between options the policy already
allowed. Anything else it says becomes "ask a person".

## Built to be safe

* **Least privilege.** In `observe` mode Kubernetes refuses it permission to change your Deployments.
* **Enforced by the cluster.** An admission policy in the API server allows memory changes and restarts only, on Deployments
  that opted in, up to a cap. Even a hijacked agent is held to it.
* **Limits outside the model.** Policy code lists the allowed options. A model, if you turn one on, can only
  pick from that list.
* **Measured outcomes.** A fix counts only after 60 seconds without a crash.
* **Automatic undo.** A raise that does not help is put back, and never over someone else's change.
* **Off switch.** One command stops it, and the agent cannot release it.
* **Audit trail.** Records are hash-chained, so an edited entry shows up.

## Results

Five 10-minute rounds on a one-node lab cluster. Every fault ran with the agent and with plain Kubernetes at the same
time.

| Fault | What the agent did | Up, with the agent | Up, plain Kubernetes |
|---|---|---|---|
| Limit too small | Raised memory once, verified | **95.8%** | 0.0% |
| Cache grows, then stays | Raised memory once, verified | **96.3%** | 10.9% |
| Slow leak | Restarted once, verified | 99.7% | 99.5% |
| Busy but healthy | Left it alone, as it should | 99.7% | 99.5% |
| Needs more than the cap | Tried once, undid it, asked a person | 0.0% | 0.0% |
| Broken settings | Left it alone, asked a person | 0.0% | 0.0% |

[Ranges, method and raw data](docs/RESULTS.md)

## Install

Needs Kubernetes 1.30+ and metrics-server. Works on Deployments you opt in. It starts in `observe` mode, so you see
what it would do before it may do anything. Read [before you start](docs/PILOT.md#know-before-you-start) first.

```bash
helm install nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 2.0.0 \
  -n nightvigil --create-namespace --set namespaces={my-app}
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled=true
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil incidents
```

| Mode | What happens |
|---|---|
| `observe` | Records what it would have done |
| `approve` | Asks, then acts on `nightvigil approve ID` |
| `auto` | Acts inside the policy; memory raises still ask unless `autoMemory=true` |

Stop it at any time: `kubectl -n nightvigil patch configmap nightvigil-control -p '{"data":{"paused":"true"}}'`

**Assistants:** `nightvigil-mcp` is a Model Context Protocol server (install with the `mcp` extra; set `NV_URL` and
`NV_ADMIN_TOKEN`). It can list incidents and pause. It cannot approve, resume or act.

## Develop

```bash
pip install -e "controller[dev,mcp]" && pytest controller && ruff check controller
(cd detector && go test ./...)
bash lab/up.sh               # k3s in Docker; never touches your kubeconfig
python lab/live_tests.py     # installs it, then: off switch, crash mid-action, approvals
bash lab/attack.sh           # 28 break-out attempts, all must be rejected
```
