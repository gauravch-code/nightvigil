# Run a 30-day pilot

For people with a Kubernetes cluster (1.30+, metrics-server) and one or two Deployments that sometimes crash,
run out of memory or ship a bad release. A home lab counts. You can stop at any step.

You need an API key for a model (or an Ollama server). Without one, every incident simply goes to a person.

## Days 1–14: it only watches

```bash
kubectl create namespace nightvigil
kubectl -n nightvigil create secret generic nv-model --from-literal=api-key=YOUR_KEY
helm install nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 3.0.0 -n nightvigil \
  --set namespaces={my-app} \
  --set agents.provider=openai --set agents.model=gpt-4.1-mini --set agents.apiKeySecret=nv-model
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled=true
```

By default it may only restart or raise memory. To let it roll back bad releases or add replicas, the app's owner
adds `nightvigil.io/allow: "restart,memory,rollback,scale"` (and `nightvigil.io/max-replicas` for scaling).

In `observe` mode (the default) its service account is not allowed to change Deployments at all. It records what
it would have done. Read it with:

```bash
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil incidents
```

For each entry, note whether you agree with the cause the agents found and the fix they chose. That agreement
rate is the number that matters most. `nightvigil show ID` shows every step the agents took.

## Days 15–30: it asks first

```bash
helm upgrade nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 3.0.0 \
  -n nightvigil --reuse-values --set mode=approve
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil approve INCIDENT_ID
```

Only go to `auto` if you agreed with nearly everything so far.

## Off switches

```bash
kubectl -n nightvigil patch configmap nightvigil-control -p '{"data":{"paused":"true"}}'  # stop now
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled-                        # one Deployment
helm -n nightvigil uninstall nightvigil                                                     # everything
```

## What you send back

Counts and times only, no names and no logs:

```bash
kubectl -n nightvigil exec deploy/nightvigil-controller -- python -m nightvigil.pilot_report
```

Paste it into a [pilot report](../../issues/new?template=pilot.yml). Nothing is sent automatically; there is no
telemetry.

## Know before you start

* Apps deployed by Argo CD or Flux are never changed directly for a lasting fix. Set `nightvigil.io/git` on them to
  get pull requests instead, with a GitHub token in `github.tokenSecret`.
* The model sees your Deployment spec (the names of environment variables, never their values), events and, unless
  `agents.readLogs=false`, recent logs. Text that looks like a secret is redacted first, but redaction can miss
  things. Pick a provider you are allowed to send that to, or run Ollama.
* Each incident costs a few model calls: about $0.003 with `gpt-4.1-mini` in the lab.
* One controller replica. If it is down, nothing is fixed, and nothing is made worse.
* Deployments only. Not StatefulSets, not CPU limits, not disks.
* `metrics-server` missing: crash and OOM detection still work, but no memory fix is ever reported as verified.
