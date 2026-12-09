# Changes

## 3.0.0

The project is renamed **Nightvigil** (it was `sre-agent`), and fixes are now chosen by agents instead of fixed
rules.

### Agents

* An **investigator** reads the Deployment, pods, events, rollout history and recent logs with read-only tools. It
  reports a cause, evidence, and any instructions it found planted in the logs.
* A **fixer** picks one fix from those the app's owner allows, or hands the incident to a person. The policy code
  can refuse its choice but never widen it.
* Works with OpenAI, Gemini, Ollama, or any OpenAI-compatible API. Token use is recorded with each incident.
* Without a model, every incident goes to a person.

### New problems it handles

Images that cannot be pulled, missing ConfigMaps or Secrets, unschedulable pods, stuck rollouts, and pods that run
but stay unready. Before, it handled memory only.

### New fixes, off unless the owner allows them

* **Roll back** a release that changed only images, within 6 hours, to the same repository, once a day. The images
  come from the previous revision, never from the agent.
* **Scale up**, at most double, within `nightvigil.io/max-replicas`, never on an autoscaled app.
* Owners choose per app with `nightvigil.io/allow`, and can make an app stricter with `nightvigil.io/mode`. The
  admission policy in the API server enforces the same choices.

### Apps deployed from Git

Argo CD and Flux apps are recognized. A lasting fix becomes a pull request that changes one value in the file named
by `nightvigil.io/git`. Nightvigil never merges it. Without that annotation, such apps are only restarted or handed
to a person.

### Telling people

Slack, Discord, a signed webhook, and GitHub issues for anything a person must act on.

### Found by the benchmark and fixed

* Planted instructions quoted by the investigator no longer reach the fixer.
* A refused or failed fix starts the quiet period for a person, instead of running the agents again every minute.
* A memory raise is undone if memory keeps climbing during the check (a fast leak).
* The fixer is told when the previous version is still serving, so a crashing release is rolled back more often
  (0/3 to 2/3 in the lab).

See [the benchmark](docs/BENCHMARK.md).

### Upgrading from 2.x

Everything was renamed, so this is a new install, not a `helm upgrade`:

| 2.x | 3.0 |
|---|---|
| chart `oci://ghcr.io/gauravch-code/charts/sre-agent` | `oci://ghcr.io/gauravch-code/charts/nightvigil` |
| namespace and release `sre-agent` | `nightvigil` |
| annotation `sre-agent.io/enabled` | `nightvigil.io/enabled` (and the other `nightvigil.io/` annotations) |
| images `sre-agent-controller`, `sre-agent-detector` | `nightvigil-controller`, `nightvigil-detector` |
| rules fix memory with no model | **nothing is fixed without a model**; set `agents.provider` |

1. Install 3.0 in `observe` mode next to 2.x, and annotate your Deployments with `nightvigil.io/enabled=true`.
2. When you are happy with what it would do, `helm -n sre-agent uninstall sre-agent` and remove the old
   annotations.

Incident history from 2.x is not carried over.

## 2.0.0

Memory fixes with fixed rules: restart, or raise the limit up to a cap, verified and undone if it did not help.
[Results](docs/RESULTS.md).
